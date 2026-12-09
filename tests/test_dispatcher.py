"""Behaviour tests for the dispatcher API helpers and the DAG workflow engine."""

import http.client
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

from conftest import load_script

_TMP = tempfile.mkdtemp(prefix="dispatcher-tests-")
os.environ["DISPATCHER_DB"] = os.path.join(_TMP, "dispatcher.db")
os.environ["TOON_PATH"] = os.path.join(_TMP, "none.toon")
os.environ["WORKFLOWS_DIR"] = os.path.join(_TMP, "workflows")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dispatcher"))

app = load_script("dispatcher/app.py", "dispatcher_app")
workflows = load_script("dispatcher/workflows.py", "dispatcher_workflows")


# The dispatcher starts a scheduler thread whenever a job is queued; keep it from running jobs in tests.
vars(app)["_try_start_pending_jobs"] = lambda: None


def _reset_db():
    if os.path.exists(os.environ["DISPATCHER_DB"]):
        os.remove(os.environ["DISPATCHER_DB"])
    app.init_db()


def test_dispatch_and_list_jobs_status_filter():
    """Jobs can be queued and listed, and the ?status= query filter still applies."""
    _reset_db()
    queued = app.dispatch(app.DispatchRequest(work_item="fix bug", priority=2))
    assert queued["status"] == "pending"
    assert [j["id"] for j in app.list_jobs()] == [queued["job_id"]]
    assert [j["id"] for j in app.list_jobs(status_filter="pending")] == [queued["job_id"]]
    assert app.list_jobs(status_filter="completed") == []


def test_status_query_parameter_keeps_its_public_name():
    """The renamed Python parameter is still exposed to clients as the 'status' query parameter."""
    for path in ("/jobs", "/triage"):
        parameters = app.app.openapi()["paths"][path]["get"]["parameters"]
        names = {p["name"] for p in parameters if p["in"] == "query"}
        assert "status" in names, (path, names)


def test_triage_create_update_and_list_filter():
    """Triage entries are created, partially updated and filtered by feedback status."""
    _reset_db()
    created = app.create_triage(app.TriageCreateRequest(issue_key="K-1", summary="s"))
    assert created["feedback_status"] == "none"
    app.update_triage("K-1", app.TriageUpdateRequest(status="done"))
    entry = app.get_triage_history("K-1")[0]
    assert entry["action_taken"] == "done"
    assert entry["summary"] == "s"
    assert app.list_triage(status_filter="none")[0]["issue_key"] == "K-1"
    assert app.list_triage(status_filter="accepted") == []


class _FakeResponse:
    """Minimal stand-in for an http.client response."""

    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        """Return the JSON-encoded body."""
        return json.dumps(self._body).encode()

    def close(self):
        """Release the response (nothing to release for the fake)."""


class _FakePodman:
    """Records libpod API requests and answers create/wait with canned responses."""

    def __init__(self):
        self.calls = []

    def request(self, method, path, body=None, headers=None):
        """Record a request."""
        self.calls.append((method, path, json.loads(body) if body else None, headers))

    def getresponse(self):
        """Return a canned response for the last request."""
        path = self.calls[-1][1]
        if path.endswith("/create"):
            return _FakeResponse(201, {"Id": "cid123"})
        if path.endswith("/wait"):
            return _FakeResponse(200, {"StatusCode": 0})
        return _FakeResponse(204, {})

    def close(self):
        """Record that the connection was closed."""
        self.calls.append(("close",))


def test_execute_job_creates_container_with_skill_prompt_and_repo_env():
    """Executing a running job creates, starts and waits for a container and marks the job completed."""
    _reset_db()
    job_id = app.dispatch(
        app.DispatchRequest(work_item="do it", skill="fix", metadata={"repo_dir": "/repo", "branch": "b"})
    )["job_id"]
    conn = app.get_db()
    conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
    conn.commit()
    conn.close()

    podman = _FakePodman()
    original = vars(app)["_podman_connection"]
    vars(app)["_podman_connection"] = lambda: podman
    try:
        vars(app)["_execute_job"](job_id)
    finally:
        vars(app)["_podman_connection"] = original

    create = next(c for c in podman.calls if isinstance(c, tuple) and len(c) > 1 and c[1].endswith("/create"))
    assert create[2]["Cmd"] == ["claude", "--prompt", "/fix do it"]
    assert create[2]["WorkingDir"] == "/repo"
    assert "DISPATCH_BRANCH=b" in create[2]["Env"]
    paths = [c[1] for c in podman.calls if len(c) > 1]
    assert any(p.endswith("/start") for p in paths)
    assert any(p.endswith("/wait") for p in paths)
    assert ("close",) in podman.calls
    job = app.get_job(job_id)
    assert job["status"] == "completed"
    assert job["exit_code"] == 0


def _run_workflow(stages, fail_stages=(), fail_fast=True):
    calls = []
    lock = threading.Lock()

    def dispatch(**job):
        stage = job["metadata"]["stage"]
        with lock:
            calls.append((stage, job["work_item"]))
        if stage in fail_stages:
            raise RuntimeError(f"boom {stage}")
        return {"ok": stage}

    workflow = workflows.Workflow(
        name="w",
        stages=[workflows.Stage(name=n, skill="s", depends_on=list(d)) for n, d in stages],
    )
    runner = workflows.WorkflowRunner(dispatch)
    run = runner.start(workflow, "item", fail_fast)
    for _ in range(500):
        if run.finished_at:
            break
        time.sleep(0.01)
    assert run.finished_at is not None
    statuses = {name: r["status"] for name, r in run.to_dict()["stages"].items()}
    return statuses, dict(calls), run


def test_workflow_passes_upstream_outputs_and_completes():
    """A dependent stage receives its upstream outputs and the run completes."""
    statuses, calls, run = _run_workflow([("a", []), ("b", ["a"])])
    assert statuses == {"a": "completed", "b": "completed"}
    assert calls["a"] == "item"
    assert json.loads(calls["b"]) == {"work_item": "item", "upstream_outputs": {"a": {"ok": "a"}}}
    assert run.status == "completed"
    assert run.created_at <= run.finished_at


def test_workflow_failure_skips_dependents():
    """A failed stage marks the run failed and its dependents are skipped."""
    statuses, calls, run = _run_workflow([("a", []), ("b", ["a"]), ("c", ["b"])], fail_stages={"a"})
    assert statuses == {"a": "failed", "b": "skipped", "c": "skipped"}
    assert list(calls) == ["a"]
    assert run.to_dict()["stages"]["a"]["error"] == "boom a"
    assert run.status == "failed"


def test_workflow_validation_errors():
    """Unknown dependencies and cycles are reported by validate()."""
    unknown = workflows.Workflow(name="w", stages=[workflows.Stage(name="a", skill="s", depends_on=["zz"])])
    assert unknown.validate() == ["Stage 'a' depends on unknown stage 'zz'"]
    cyclic = workflows.Workflow(
        name="w",
        stages=[
            workflows.Stage(name="a", skill="s", depends_on=["b"]),
            workflows.Stage(name="b", skill="s", depends_on=["a"]),
        ],
    )
    assert cyclic.validate() == ["Workflow contains a cycle in its dependency graph"]


def test_load_all_workflows_skips_unloadable_files():
    """Workflow YAML files load by name; unloadable files are skipped."""
    directory = Path(tempfile.mkdtemp(prefix="wf-", dir=_TMP))
    (directory / "one.yaml").write_text(
        json.dumps({"name": "one", "stages": [{"name": "a", "skill": "s"}]}), encoding="utf-8"
    )
    (directory / "bad.yml").write_text("{not valid", encoding="utf-8")
    loaded = workflows.load_all_workflows(str(directory))
    assert list(loaded) == ["one"]
    assert [s.name for s in loaded["one"].stages] == ["a"]


class _StopLoop(BaseException):
    """Raised from a patched time.sleep to break out of an endless background loop."""


def _raiser(exc):
    def _raise(*_args, **_kwargs):
        raise exc

    return _raise


def _run_loop_twice(loop, sleeps=2):
    """Run an endless loop function until its post-iteration time.sleep has been reached *sleeps* times."""
    calls = {"sleeps": 0}
    original_sleep = time.sleep

    def fake_sleep(_seconds):
        calls["sleeps"] += 1
        if calls["sleeps"] >= sleeps:
            raise _StopLoop

    vars(app.time)["sleep"] = fake_sleep
    try:
        loop()
    except _StopLoop:
        pass
    finally:
        vars(app.time)["sleep"] = original_sleep
    return calls["sleeps"]


def _patch_app(name, value):
    original = vars(app)[name]
    vars(app)[name] = value
    return original


_DB_FAILURES = [sqlite3.OperationalError("database is locked"), sqlite3.DatabaseError("file is not a database")]


def test_count_jobs_returns_zero_on_database_failures():
    """The health check reports 0 jobs instead of failing when the database cannot be read."""
    for exc in _DB_FAILURES:
        original = _patch_app("get_db", _raiser(exc))
        try:
            assert vars(app)["_count_jobs"]() == 0
        finally:
            vars(app)["get_db"] = original


def test_polling_loop_survives_injected_failures():
    """Each polling iteration logs database, trigger-config and poller failures and keeps looping."""
    failures = _DB_FAILURES + [
        json.JSONDecodeError("bad config", "{", 0),
        importlib.import_module("subprocess").SubprocessError("gh timed out"),
        FileNotFoundError("gh"),
        ValueError("bad request"),
        TypeError("not a mapping"),
        AttributeError("no get"),
    ]
    for exc in failures:
        original = _patch_app("get_db", _raiser(exc))
        try:
            assert _run_loop_twice(vars(app)["_polling_loop"]) == 2, exc
        finally:
            vars(app)["get_db"] = original


def test_polling_loop_survives_bad_trigger_config_and_dispatch_errors():
    """A trigger whose config is invalid JSON, or a dispatch failure, does not stop polling."""
    _reset_db()
    conn = app.get_db()
    conn.execute(
        "INSERT INTO triggers (source, repo, event_type, enabled, config) VALUES ('jira', 'P', 'Bug', 1, '{bad')"
    )
    conn.commit()
    conn.close()
    assert _run_loop_twice(vars(app)["_polling_loop"]) == 2

    conn = app.get_db()
    conn.execute("UPDATE triggers SET config='{}'")
    conn.commit()
    conn.close()
    original_poll = _patch_app("_poll_jira", lambda *_a, **_k: ["jira:P-1"])
    original_dispatch = _patch_app("dispatch", _raiser(sqlite3.OperationalError("database is locked")))
    try:
        assert _run_loop_twice(vars(app)["_polling_loop"]) == 2
    finally:
        vars(app)["_poll_jira"] = original_poll
        vars(app)["dispatch"] = original_dispatch


def test_scheduler_loop_survives_injected_failures():
    """The scheduler loop logs database/thread failures from _try_start_pending_jobs and keeps looping."""
    failures = _DB_FAILURES + [RuntimeError("can't start new thread"), TypeError("NoneType"), IndexError("no column")]
    for exc in failures:
        original = _patch_app("_try_start_pending_jobs", _raiser(exc))
        try:
            assert _run_loop_twice(vars(app)["_scheduler_loop"]) == 2, exc
        finally:
            vars(app)["_try_start_pending_jobs"] = original


def _running_job():
    _reset_db()
    job_id = app.dispatch(app.DispatchRequest(work_item="do it", skill="fix"))["job_id"]
    conn = app.get_db()
    conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
    conn.commit()
    conn.close()
    return job_id


def test_execute_job_marks_job_failed_on_injected_failures():
    """Podman transport, protocol, payload and database failures mark the job failed instead of escaping."""
    failures = [
        FileNotFoundError("/run/podman/podman.sock"),
        ConnectionRefusedError("podman proxy down"),
        http.client.BadStatusLine("garbage"),
        http.client.IncompleteRead(b""),
        json.JSONDecodeError("bad metadata", "{", 0),
        TypeError("metadata is not a mapping"),
        AttributeError("metadata has no get"),
        sqlite3.OperationalError("database is locked"),
    ]
    for exc in failures:
        job_id = _running_job()
        original_podman = _patch_app("_podman_connection", _raiser(exc))
        original_start = _patch_app("_try_start_pending_jobs", lambda: None)
        try:
            vars(app)["_execute_job"](job_id)
        finally:
            vars(app)["_podman_connection"] = original_podman
            vars(app)["_try_start_pending_jobs"] = original_start
        job = app.get_job(job_id)
        assert job["status"] == "failed", exc
        assert job["error"] == str(exc)


def _run_workflow_with_dispatch_error(exc):
    def dispatch(**_job):
        raise exc

    workflow = workflows.Workflow(name="w", stages=[workflows.Stage(name="a", skill="s", depends_on=[])])
    run = workflows.WorkflowRunner(dispatch).start(workflow, "item", True)
    for _ in range(500):
        if run.finished_at:
            break
        time.sleep(0.01)
    assert run.finished_at is not None
    return run


def test_workflow_stage_records_injected_dispatch_failures():
    """A stage whose dispatch raises a database, timeout, job or data error is recorded as failed."""
    failures = _DB_FAILURES + [
        TimeoutError("Job did not complete within 30 minutes"),
        RuntimeError("Job abc failed: no details"),
        ValueError("invalid request"),
        TypeError("not serializable"),
        KeyError("job_id"),
        AttributeError("no attribute"),
    ]
    for exc in failures:
        run = _run_workflow_with_dispatch_error(exc)
        stage = run.to_dict()["stages"]["a"]
        assert stage["status"] == "failed", exc
        assert stage["error"] == str(exc)
        assert run.status == "failed"


def test_load_all_workflows_skips_each_load_failure():
    """Unreadable, invalid, empty or incomplete workflow files are skipped while valid ones load."""
    directory = Path(tempfile.mkdtemp(prefix="wf-skip-", dir=_TMP))
    (directory / "good.yaml").write_text(
        json.dumps({"name": "good", "stages": [{"name": "a", "skill": "s"}]}), encoding="utf-8"
    )
    (directory / "invalid.yml").write_text("a: [", encoding="utf-8")
    (directory / "empty.yaml").write_text("", encoding="utf-8")
    (directory / "list.yml").write_text("- a\n- b\n", encoding="utf-8")
    (directory / "nokey.yaml").write_text(json.dumps({"stages": []}), encoding="utf-8")
    (directory / "badstage.yml").write_text(json.dumps({"name": "x", "stages": [{"skill": "s"}]}), encoding="utf-8")
    (directory / "binary.yaml").write_bytes(b"\xff\xfe\x00bad")
    loaded = workflows.load_all_workflows(str(directory))
    assert list(loaded) == ["good"]


def test_load_all_workflows_skips_files_when_pyyaml_is_missing():
    """Without PyYAML, load_workflow raises ImportError and load_all_workflows skips the file."""
    directory = Path(tempfile.mkdtemp(prefix="wf-noyaml-", dir=_TMP))
    (directory / "one.yaml").write_text(json.dumps({"name": "one", "stages": []}), encoding="utf-8")
    saved = sys.modules.get("yaml")
    sys.modules["yaml"] = None
    try:
        assert ImportError in vars(workflows)["_workflow_load_errors"]()
        assert workflows.load_all_workflows(str(directory)) == {}
    finally:
        if saved is None:
            del sys.modules["yaml"]
        else:
            sys.modules["yaml"] = saved
    assert list(workflows.load_all_workflows(str(directory))) == ["one"]
