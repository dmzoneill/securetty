"""securetty dispatcher — work item router and agent launcher."""

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from metrics import record_job_complete, render_metrics
from pydantic import BaseModel, Field

_workflows = __import__("workflows")
WorkflowRunner, load_all_workflows = _workflows.WorkflowRunner, _workflows.load_all_workflows

app = FastAPI(title="securetty-dispatcher", version="1.0.0")

DB_PATH = os.environ.get("DISPATCHER_DB", "/data/dispatcher.db")
TOON_PATH = os.environ.get("TOON_PATH", "/config/workflows.toon")
PODMAN_SOCKET = os.environ.get("PODMAN_SOCKET", "/run/podman/podman.sock")
SECURETTY_IMAGE = os.environ.get("SECURETTY_IMAGE", "securetty_dev")
SECURETTY_NETWORK = os.environ.get("SECURETTY_NETWORK", "securetty")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "300"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "3"))
WORKFLOWS_DIR = os.environ.get("WORKFLOWS_DIR", str(Path(__file__).resolve().parent.parent / "workflows"))

_scheduler_lock = threading.Lock()


def get_db():
    """Open a SQLite connection to the dispatcher database with row access by column name."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    """Create the jobs, triggers and triage_history tables if they do not exist."""
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            work_item TEXT NOT NULL,
            skill TEXT,
            agent TEXT DEFAULT 'claude',
            status TEXT DEFAULT 'pending',
            source TEXT DEFAULT 'cli',
            priority INTEGER DEFAULT 5,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            exit_code INTEGER,
            error TEXT,
            metadata TEXT DEFAULT '{}'
        )
    """)
    # Migration: add priority column to existing databases
    try:
        conn.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 5")
    except sqlite3.OperationalError:
        pass  # Column already exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS triggers (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            repo TEXT NOT NULL,
            event_type TEXT NOT NULL,
            poll_interval INTEGER DEFAULT 300,
            last_checked TEXT,
            enabled INTEGER DEFAULT 1,
            config TEXT DEFAULT '{}'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS triage_history (
            id TEXT PRIMARY KEY,
            issue_key TEXT NOT NULL,
            project TEXT,
            summary TEXT,
            classification TEXT,
            action_taken TEXT,
            job_id TEXT,
            pr_url TEXT,
            feedback_status TEXT DEFAULT 'none',
            created_at TEXT NOT NULL,
            updated_at TEXT,
            duration_seconds REAL,
            outcome TEXT,
            metadata TEXT DEFAULT '{}'
        )
    """)
    conn.commit()
    conn.close()


def load_toon():
    """Parse workflows.toon CSV into routing rules."""
    rules = []
    if not os.path.exists(TOON_PATH):
        return rules
    with open(TOON_PATH, encoding="utf-8") as f:
        header = None
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            if header is None:
                header = parts
                continue
            if len(parts) >= len(header):
                rule = dict(zip(header, parts))
                rules.append(rule)
    return rules


def match_skill(work_item: str, rules: list) -> dict | None:
    """Match a work item to a skill via trigger keywords."""
    work_lower = work_item.lower()
    for rule in rules:
        triggers = [t.strip().lower() for t in rule.get("triggers", "").split(";") if t.strip()]
        for trigger in triggers:
            if trigger in work_lower:
                return rule
    return None


class DescribedModel(BaseModel):
    """Pydantic base adding small description helpers for the dispatcher's request models."""

    def field_names(self) -> list[str]:
        """Return the names of the model's fields."""
        return list(type(self).model_fields)

    def describe(self) -> str:
        """Return the model name and its field names."""
        return f"{type(self).__name__}({', '.join(self.field_names())})"


class DispatchRequest(DescribedModel):
    """Request body for POST /dispatch."""

    work_item: str
    agent: str = "claude"
    skill: str | None = None
    source: str = "cli"
    priority: int = Field(default=5, ge=1, le=10, description="Job priority (1=highest, 10=lowest)")
    metadata: dict = Field(default_factory=dict)


class WebhookPayload(DescribedModel):
    """Generic webhook payload."""

    event: str = ""
    repo: str = ""
    data: dict = Field(default_factory=dict)


class TriageCreateRequest(DescribedModel):
    """Request body for creating a triage history entry."""

    issue_key: str
    project: str | None = None
    summary: str | None = None
    classification: str | None = None
    action_taken: str | None = None
    job_id: str | None = None
    pr_url: str | None = None
    feedback_status: str = "none"
    duration_seconds: float | None = None
    outcome: str | None = None
    metadata: dict = Field(default_factory=dict)


class TriageUpdateRequest(DescribedModel):
    """Request body for updating the latest triage entry of an issue."""

    status: str | None = None
    feedback_status: str | None = None
    pr_url: str | None = None
    outcome: str | None = None


@app.on_event("startup")
def startup():
    """Initialise the database when the application starts."""
    init_db()


@app.get("/health")
def health():
    """Health check returning the total number of jobs."""
    return {"status": "ok", "jobs": _count_jobs()}


@app.get("/metrics")
def metrics():
    """Expose Prometheus metrics in text exposition format."""
    return Response(content=render_metrics(), media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/status")
def status():
    """Return job counts, queue depth and scheduler settings."""
    conn = get_db()
    counts = {}
    for s in ["pending", "running", "completed", "failed"]:
        row = conn.execute("SELECT COUNT(*) as c FROM jobs WHERE status=?", (s,)).fetchone()
        counts[s] = row["c"]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    completed_today = conn.execute(
        "SELECT COUNT(*) as c FROM jobs WHERE status='completed' AND finished_at LIKE ?",
        (f"{today}%",),
    ).fetchone()["c"]
    conn.close()
    rules = load_toon()
    return {
        "status": "ok",
        "jobs": counts,
        "queue_depth": counts["pending"],
        "running_count": counts["running"],
        "completed_today": completed_today,
        "max_concurrent_jobs": MAX_CONCURRENT_JOBS,
        "skills": len(rules),
        "poll_interval": POLL_INTERVAL,
    }


@app.post("/dispatch")
def dispatch(req: DispatchRequest):
    """Queue a work item as a pending job and wake the scheduler."""
    rules = load_toon()
    skill = req.skill
    if not skill:
        matched = match_skill(req.work_item, rules)
        if matched:
            skill = matched.get("skill_name")

    job_id = str(uuid.uuid4())[:8]
    now = datetime.now(timezone.utc).isoformat()

    conn = get_db()
    conn.execute(
        "INSERT INTO jobs (id, work_item, skill, agent, status, source,"
        " priority, created_at, metadata) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            job_id,
            req.work_item,
            skill,
            req.agent,
            "pending",
            req.source,
            req.priority,
            now,
            json.dumps(req.metadata),
        ),
    )
    conn.commit()
    conn.close()

    # Trigger scheduler to pick up the new job if slots are available
    threading.Thread(target=_try_start_pending_jobs, daemon=True).start()

    return {"job_id": job_id, "skill": skill, "agent": req.agent, "priority": req.priority, "status": "pending"}


@app.get("/jobs")
def list_jobs(status_filter: Annotated[str | None, Query(alias="status")] = None, limit: int = 50):
    """List recent jobs, optionally filtered by status."""
    conn = get_db()
    if status_filter:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?", (status_filter, limit)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    """Return a single job by id."""
    conn = get_db()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    return dict(row)


@app.delete("/jobs/{job_id}")
def cancel_job(job_id: str):
    """Cancel a job if it is still pending."""
    conn = get_db()
    conn.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND status='pending'", (job_id,))
    conn.commit()
    conn.close()
    return {"job_id": job_id, "status": "cancelled"}


@app.post("/jobs/{job_id}/retry")
def retry_job(job_id: str):
    """Re-queue a failed job for execution."""
    conn = get_db()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")
    if row["status"] != "failed":
        conn.close()
        raise HTTPException(status_code=400, detail="Only failed jobs can be retried")
    conn.execute(
        "UPDATE jobs SET status='pending', started_at=NULL, finished_at=NULL, exit_code=NULL, error=NULL WHERE id=?",
        (job_id,),
    )
    conn.commit()
    conn.close()

    threading.Thread(target=_try_start_pending_jobs, daemon=True).start()

    return {"job_id": job_id, "status": "pending"}


class ProgressUpdate(DescribedModel):
    """Progress update sent by a running agent."""

    stage: str
    progress: int | None = None
    message: str | None = None


@app.post("/jobs/{job_id}/progress")
def update_progress(job_id: str, update: ProgressUpdate):
    """Accept progress updates from running agents."""
    conn = get_db()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")
    meta = json.loads(row["metadata"] or "{}")
    if "progress_history" not in meta:
        meta["progress_history"] = []
    meta["progress_history"].append(
        {
            "stage": update.stage,
            "progress": update.progress,
            "message": update.message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    meta["current_stage"] = update.stage
    meta["current_progress"] = update.progress
    conn.execute("UPDATE jobs SET metadata=? WHERE id=?", (json.dumps(meta), job_id))
    conn.commit()
    conn.close()
    return {"job_id": job_id, "stage": update.stage, "progress": update.progress}


@app.get("/jobs/{job_id}/progress")
def get_progress(job_id: str):
    """Get progress history for a job."""
    conn = get_db()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    meta = json.loads(row["metadata"] or "{}")
    return {
        "job_id": job_id,
        "status": row["status"],
        "current_stage": meta.get("current_stage"),
        "current_progress": meta.get("current_progress"),
        "history": meta.get("progress_history", []),
    }


@app.post("/webhook/github")
async def webhook_github(request: Request):
    """Handle a GitHub webhook by queueing a matching work item."""
    body = await request.json()
    event = request.headers.get("X-GitHub-Event", "unknown")
    repo = body.get("repository", {}).get("full_name", "unknown")
    return _handle_webhook("github", event, repo)


@app.post("/webhook/gitlab")
async def webhook_gitlab(request: Request):
    """Handle a GitLab webhook by queueing a matching work item."""
    body = await request.json()
    event = body.get("object_kind", "unknown")
    repo = body.get("project", {}).get("path_with_namespace", "unknown")
    return _handle_webhook("gitlab", event, repo)


@app.post("/webhook/jira")
async def webhook_jira(request: Request):
    """Handle a Jira webhook by queueing a matching work item."""
    body = await request.json()
    event = body.get("webhookEvent", "unknown")
    key = body.get("issue", {}).get("key", "unknown")
    return _handle_webhook("jira", event, key)


@app.post("/triggers")
def create_trigger(source: str, repo: str, event_type: str, poll_interval: int = 300, config: dict | None = None):
    """Create a polling trigger for a repository event source."""
    trigger_id = str(uuid.uuid4())[:8]
    conn = get_db()
    conn.execute(
        "INSERT INTO triggers (id, source, repo, event_type, poll_interval, config) VALUES (?,?,?,?,?,?)",
        (trigger_id, source, repo, event_type, poll_interval, json.dumps(config or {})),
    )
    conn.commit()
    conn.close()
    return {"trigger_id": trigger_id, "source": source, "repo": repo}


@app.get("/triggers")
def list_triggers():
    """List enabled polling triggers."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM triggers WHERE enabled=1").fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.delete("/triggers/{trigger_id}")
def delete_trigger(trigger_id: str):
    """Delete a polling trigger."""
    conn = get_db()
    conn.execute("DELETE FROM triggers WHERE id=?", (trigger_id,))
    conn.commit()
    conn.close()
    return {"deleted": trigger_id}


# ---------------------------------------------------------------------------
# Triage history endpoints
# ---------------------------------------------------------------------------


@app.post("/triage")
def create_triage(req: TriageCreateRequest):
    """Create a new triage history entry."""
    triage_id = str(uuid.uuid4())[:8]
    now = datetime.now(timezone.utc).isoformat()

    conn = get_db()
    conn.execute(
        """INSERT INTO triage_history
           (id, issue_key, project, summary, classification, action_taken,
            job_id, pr_url, feedback_status, created_at, updated_at,
            duration_seconds, outcome, metadata)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            triage_id,
            req.issue_key,
            req.project,
            req.summary,
            req.classification,
            req.action_taken,
            req.job_id,
            req.pr_url,
            req.feedback_status,
            now,
            now,
            req.duration_seconds,
            req.outcome,
            json.dumps(req.metadata),
        ),
    )
    conn.commit()
    conn.close()

    return {
        "id": triage_id,
        "issue_key": req.issue_key,
        "feedback_status": req.feedback_status,
        "created_at": now,
    }


@app.get("/triage/{issue_key}")
def get_triage_history(issue_key: str):
    """Return all triage history entries for a given issue key."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM triage_history WHERE issue_key=? ORDER BY created_at DESC",
        (issue_key,),
    ).fetchall()
    conn.close()
    if not rows:
        raise HTTPException(status_code=404, detail=f"No triage history for {issue_key}")
    return [dict(r) for r in rows]


@app.put("/triage/{issue_key}")
def update_triage(issue_key: str, req: TriageUpdateRequest):
    """Update the most recent triage entry for an issue key."""
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM triage_history WHERE issue_key=? ORDER BY created_at DESC LIMIT 1",
        (issue_key,),
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"No triage history for {issue_key}")

    params = [
        datetime.now(timezone.utc).isoformat(),
        req.status,
        req.feedback_status,
        req.pr_url,
        req.outcome,
        row["id"],
    ]
    conn.execute(
        "UPDATE triage_history SET updated_at=?, action_taken=COALESCE(?, action_taken), "
        "feedback_status=COALESCE(?, feedback_status), pr_url=COALESCE(?, pr_url), "
        "outcome=COALESCE(?, outcome) WHERE id=?",
        params,
    )
    conn.commit()
    conn.close()

    return {"issue_key": issue_key, "updated": True}


@app.get("/triage")
def list_triage(status_filter: Annotated[str | None, Query(alias="status")] = None, limit: int = 50):
    """List recent triage entries, optionally filtered by feedback_status."""
    conn = get_db()
    if status_filter:
        rows = conn.execute(
            "SELECT * FROM triage_history WHERE feedback_status=? ORDER BY created_at DESC LIMIT ?",
            (status_filter, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM triage_history ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Workflow composition engine
# ---------------------------------------------------------------------------


def _dispatch_for_workflow(
    work_item: str,
    skill: str,
    agent: str = "claude",
    metadata: dict | None = None,
) -> dict:
    """Blocking dispatch: create a job and poll until it finishes.

    Used by WorkflowRunner so that stage dependencies are honoured.
    """
    req = DispatchRequest(
        work_item=work_item,
        skill=skill,
        agent=agent,
        source="workflow",
        metadata=metadata or {},
    )
    result = dispatch(req)
    job_id = result["job_id"]

    # Poll for completion (check every 2 s, up to 30 min).
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        time.sleep(2)
        conn = get_db()
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        conn.close()
        if not row:
            raise RuntimeError(f"Job {job_id} disappeared")
        if row["status"] in ("completed", "failed", "cancelled"):
            if row["status"] != "completed":
                raise RuntimeError(f"Job {job_id} {row['status']}: {row['error'] or 'no details'}")
            return dict(row)

    raise TimeoutError(f"Job {job_id} did not complete within 30 minutes")


_workflow_runner = WorkflowRunner(dispatch_fn=_dispatch_for_workflow)


class WorkflowRunRequest(DescribedModel):
    """Request body for starting a workflow run."""

    workflow: str
    work_item: str
    fail_fast: bool = Field(default=True, description="Stop on first stage failure")


@app.get("/workflows")
def list_workflows():
    """List available workflow definitions loaded from YAML."""
    workflows = load_all_workflows(WORKFLOWS_DIR)
    return [
        {
            "name": wf.name,
            "stages": [
                {
                    "name": s.name,
                    "skill": s.skill,
                    "agent": s.agent,
                    "depends_on": s.depends_on,
                }
                for s in wf.stages
            ],
        }
        for wf in workflows.values()
    ]


@app.post("/workflows/run")
def run_workflow(req: WorkflowRunRequest):
    """Start a workflow execution. Returns a workflow_id for status polling."""
    workflows = load_all_workflows(WORKFLOWS_DIR)
    wf = workflows.get(req.workflow)
    if not wf:
        raise HTTPException(
            status_code=404,
            detail=f"Workflow '{req.workflow}' not found. Available: {list(workflows.keys())}",
        )

    try:
        run = _workflow_runner.start(wf, req.work_item, req.fail_fast)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "workflow_id": run.id,
        "workflow_name": wf.name,
        "work_item": req.work_item,
        "status": run.status,
    }


@app.get("/workflows/{workflow_id}")
def get_workflow_status(workflow_id: str):
    """Return workflow status with per-stage breakdown."""
    run = _workflow_runner.get_run(workflow_id)
    if not run:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return run.to_dict()


def _count_jobs():
    try:
        conn = get_db()
        row = conn.execute("SELECT COUNT(*) as c FROM jobs").fetchone()
        conn.close()
        return row["c"]
    except (sqlite3.Error, OSError, IndexError, TypeError):
        return 0


def _handle_webhook(source: str, event: str, repo: str):
    work_item = f"{source}:{event}:{repo}"
    req = DispatchRequest(work_item=work_item, source=f"webhook:{source}", metadata={"event": event, "repo": repo})
    return dispatch(req)


def _try_start_pending_jobs():
    """Check for pending jobs and start them if concurrency limits allow."""
    with _scheduler_lock:
        conn = get_db()
        running_count = conn.execute("SELECT COUNT(*) as c FROM jobs WHERE status='running'").fetchone()["c"]
        available_slots = MAX_CONCURRENT_JOBS - running_count
        if available_slots <= 0:
            conn.close()
            return

        pending = conn.execute(
            "SELECT id FROM jobs WHERE status='pending' ORDER BY priority ASC, created_at ASC LIMIT ?",
            (available_slots,),
        ).fetchall()
        if not pending:
            conn.close()
            return

        now = datetime.now(timezone.utc).isoformat()
        job_ids = []
        for row in pending:
            conn.execute(
                "UPDATE jobs SET status='running', started_at=? WHERE id=? AND status='pending'",
                (now, row["id"]),
            )
            job_ids.append(row["id"])
        conn.commit()
        conn.close()

        for jid in job_ids:
            threading.Thread(target=_execute_job, args=(jid,), daemon=True).start()


def _podman_connection() -> http.client.HTTPConnection:
    """Connect to podman via Unix socket or TCP proxy."""
    if PODMAN_SOCKET.startswith("tcp://"):
        host_port = PODMAN_SOCKET[6:]
        return http.client.HTTPConnection(host_port, timeout=1800)
    unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    unix_sock.connect(PODMAN_SOCKET)
    conn = http.client.HTTPConnection("localhost")
    conn.sock = unix_sock
    return conn


def _container_create_body(job_id: str, row: sqlite3.Row) -> dict:
    """Build the libpod container-create payload for a dispatched job."""
    job = dict(row)
    agent = job["agent"]
    skill = job["skill"]
    prompt = f"/{skill} {job['work_item']}" if skill else job["work_item"]

    meta = json.loads(job["metadata"] or "{}")
    env_vars = [
        f"DISPATCH_JOB_ID={job_id}",
        f"DISPATCH_CALLBACK_URL=http://securetty-dispatcher:8900/jobs/{job_id}/progress",
    ]
    repo_dir = meta.get("repo_dir", "")
    if repo_dir:
        env_vars.append(f"DISPATCH_WORK_DIR={repo_dir}")
        env_vars.append(f"DISPATCH_BRANCH={meta.get('branch', '')}")
        env_vars.append(f"DISPATCH_JIRA_KEY={meta.get('jira_key', '')}")

    create_body = {
        "Image": SECURETTY_IMAGE,
        "Cmd": [agent, "--prompt", prompt],
        "Env": env_vars,
        "WorkingDir": repo_dir or "",
        "HostConfig": {
            "NetworkMode": SECURETTY_NETWORK,
            "AutoRemove": True,
        },
        "Name": f"securetty-dispatch-{job_id}",
    }
    if not repo_dir:
        del create_body["WorkingDir"]
    return create_body


def _run_job_container(podman: http.client.HTTPConnection, create_body: dict) -> tuple[str, int | None, str | None]:
    """Create, start and wait for the job container.

    Returns (status, exit_code, error) where error is the JSON error body if the
    container could not be created.
    """
    podman.request(
        "POST",
        "/v4.0.0/libpod/containers/create",
        body=json.dumps(create_body),
        headers={"Content-Type": "application/json"},
    )
    resp = podman.getresponse()
    result = json.loads(resp.read())

    if resp.status not in (200, 201):
        return "failed", None, json.dumps(result)

    container_id = result.get("Id", "")
    podman.request("POST", f"/v4.0.0/libpod/containers/{container_id}/start")
    start_resp = podman.getresponse()
    start_resp.read()

    podman.request("POST", f"/v4.0.0/libpod/containers/{container_id}/wait")
    wait_resp = podman.getresponse()
    exit_code = json.loads(wait_resp.read()).get("StatusCode", -1)
    return ("completed" if exit_code == 0 else "failed"), exit_code, None


def _execute_job(job_id: str):
    """Execute a dispatched job by launching an agent container via podman socket."""
    conn = get_db()
    row = conn.execute("SELECT * FROM jobs WHERE id=? AND status='running'", (job_id,)).fetchone()
    if not row:
        conn.close()
        return

    agent = row["agent"]
    skill = row["skill"]
    job_start = time.monotonic()
    final_status = "failed"
    final_exit_code = None

    try:
        create_body = _container_create_body(job_id, row)
        podman = _podman_connection()
        try:
            final_status, exit_code, create_error = _run_job_container(podman, create_body)
        finally:
            podman.close()

        if create_error is not None:
            conn.execute(
                "UPDATE jobs SET status='failed', error=? WHERE id=?",
                (create_error, job_id),
            )
        else:
            final_exit_code = exit_code
            conn.execute(
                "UPDATE jobs SET status=?, finished_at=?, exit_code=? WHERE id=?",
                (final_status, datetime.now(timezone.utc).isoformat(), exit_code, job_id),
            )

    except (
        sqlite3.Error,
        OSError,
        http.client.HTTPException,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
    ) as e:
        print(f"Job {job_id} failed: {e}", file=sys.stderr)
        conn.execute(
            "UPDATE jobs SET status='failed', error=? WHERE id=?",
            (str(e), job_id),
        )

    conn.commit()
    conn.close()

    duration = time.monotonic() - job_start
    record_job_complete(
        agent=agent,
        skill=skill,
        status=final_status,
        duration_seconds=duration,
        exit_code=final_exit_code,
    )

    # Slot freed — trigger scheduler to pick up next pending job
    threading.Thread(target=_try_start_pending_jobs, args=(), daemon=True).start()


def _polling_loop():
    """Background thread polling configured trigger sources."""
    while True:
        try:
            conn = get_db()
            triggers = conn.execute("SELECT * FROM triggers WHERE enabled=1").fetchall()
            conn.close()

            for trigger in triggers:
                source = trigger["source"]
                repo = trigger["repo"]
                event_type = trigger["event_type"]
                config = json.loads(trigger["config"] or "{}")

                events = []
                if source == "github":
                    events = _poll_github(repo, event_type)
                elif source == "gitlab":
                    events = _poll_gitlab(repo, event_type)
                elif source == "jira":
                    events = _poll_jira(repo, event_type, config)

                for event in events:
                    req = DispatchRequest(
                        work_item=event, source=f"poll:{source}", metadata={"repo": repo, "trigger_id": trigger["id"]}
                    )
                    dispatch(req)

                conn = get_db()
                conn.execute(
                    "UPDATE triggers SET last_checked=? WHERE id=?",
                    (datetime.now(timezone.utc).isoformat(), trigger["id"]),
                )
                conn.commit()
                conn.close()

        except (
            sqlite3.Error,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
        ) as e:
            print(f"Polling error: {e}", file=sys.stderr)

        time.sleep(POLL_INTERVAL)


def _poll_github(repo: str, event_type: str) -> list:
    """Poll GitHub for new events. Returns list of work item strings."""
    result = subprocess.run(
        ["gh", "api", f"/repos/{repo}/events", "--jq", f'[.[] | select(.type=="{event_type}") | .id] | join(",")'],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        return []
    return [f"github:{event_type}:{repo}:{eid}" for eid in result.stdout.strip().split(",") if eid]


def _poll_gitlab(repo: str, event_type: str) -> list:
    """Poll GitLab for new events."""
    result = subprocess.run(
        ["glab", "api", f"projects/{repo}/events", "--per-page", "10"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        return []
    try:
        events = json.loads(result.stdout)
        return [
            f"gitlab:{e.get('action_name', 'unknown')}:{repo}" for e in events if e.get("action_name") == event_type
        ]
    except (json.JSONDecodeError, TypeError):
        return []


def _poll_jira(project: str, event_type: str, config: dict) -> list:
    """Poll Jira for issues matching criteria."""
    jql = config.get("jql", f"project={project} AND status='{event_type}' AND updated >= -5m")
    encoded_jql = urllib.parse.quote(jql, safe="")
    jira_url = os.environ.get("JIRA_URL", "")
    result = subprocess.run(
        ["curl", "-sf", f"{jira_url}/rest/api/2/search?jql={encoded_jql}&maxResults=10"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout)
        return [f"jira:{issue['key']}" for issue in data.get("issues", [])]
    except (json.JSONDecodeError, TypeError, KeyError):
        return []


def _scheduler_loop():
    """Background thread that checks for pending jobs every 10 seconds."""
    while True:
        try:
            _try_start_pending_jobs()
        except (sqlite3.Error, OSError, RuntimeError, TypeError, IndexError) as e:
            print(f"Scheduler error: {e}", file=sys.stderr)
        time.sleep(10)


# Start scheduler thread on startup
@app.on_event("startup")
def start_scheduler():
    """Start the background scheduler thread."""
    t = threading.Thread(target=_scheduler_loop, daemon=True)
    t.start()


# Start polling thread on startup
@app.on_event("startup")
def start_polling():
    """Start the background trigger-polling thread."""
    t = threading.Thread(target=_polling_loop, daemon=True)
    t.start()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8900"))
    tls_cert = os.environ.get("TLS_CERT", "/certs/dispatcher.crt")
    tls_key = os.environ.get("TLS_KEY", "/certs/dispatcher.key")

    kwargs: dict[str, Any] = {"host": os.environ.get("DISPATCHER_HOST", "127.0.0.1"), "port": port}
    if os.path.exists(tls_cert) and os.path.exists(tls_key):
        kwargs["ssl_certfile"] = tls_cert
        kwargs["ssl_keyfile"] = tls_key

    uvicorn.run(app, **kwargs)
