"""DAG-based workflow composition engine for multi-step job orchestration."""

import importlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class StageStatus(str, Enum):
    """Lifecycle states of a single workflow stage."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class Stage:
    """A single step in a workflow DAG."""

    name: str
    skill: str
    agent: str = "claude"
    depends_on: list[str] = field(default_factory=list)


@dataclass
class Workflow:
    """A named workflow composed of stages with dependency edges."""

    name: str
    stages: list[Stage] = field(default_factory=list)

    @property
    def edges(self) -> dict[str, list[str]]:
        """Dependency edges: stage_name -> list of upstream stage names."""
        return {s.name: list(s.depends_on) for s in self.stages}

    def validate(self) -> list[str]:
        """Validate the workflow DAG. Returns a list of error strings (empty if valid)."""
        errors = []
        stage_names = {s.name for s in self.stages}

        seen: set[str] = set()
        for s in self.stages:
            if s.name in seen:
                errors.append(f"Duplicate stage name: {s.name}")
            seen.add(s.name)

        for s in self.stages:
            for dep in s.depends_on:
                if dep not in stage_names:
                    errors.append(f"Stage '{s.name}' depends on unknown stage '{dep}'")

        if not errors:
            try:
                topological_sort(self.stages)
            except ValueError as exc:
                errors.append(str(exc))

        return errors


def topological_sort(stages: list[Stage]) -> list[Stage]:
    """Kahn's algorithm -- returns stages in dependency order.

    Raises ValueError if the graph contains a cycle.
    """
    stage_map = {s.name: s for s in stages}
    in_degree: dict[str, int] = {s.name: 0 for s in stages}
    dependents: dict[str, list[str]] = defaultdict(list)

    for s in stages:
        for dep in s.depends_on:
            dependents[dep].append(s.name)
            in_degree[s.name] += 1

    queue = deque(name for name, deg in in_degree.items() if deg == 0)
    result: list[Stage] = []

    while queue:
        name = queue.popleft()
        result.append(stage_map[name])
        for dependent in dependents[name]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                queue.append(dependent)

    if len(result) != len(stages):
        raise ValueError("Workflow contains a cycle in its dependency graph")

    return result


@dataclass
class StageResult:
    """Execution result for a single workflow stage."""

    stage_name: str
    status: StageStatus
    started_at: str | None = None
    finished_at: str | None = None
    output: Any = None
    error: str | None = None


class WorkflowRun:
    """Tracks the state of a single workflow execution."""

    def __init__(
        self,
        workflow: Workflow,
        work_item: str,
        fail_fast: bool = True,
    ):
        self.id: str = str(uuid.uuid4())[:8]
        self.workflow = workflow
        self.work_item = work_item
        self.fail_fast = fail_fast
        self._timestamps: dict[str, str | None] = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
        }
        self.stage_results: dict[str, StageResult] = {}
        self.lock = threading.Lock()

        for stage in workflow.stages:
            self.stage_results[stage.name] = StageResult(
                stage_name=stage.name,
                status=StageStatus.PENDING,
            )

    @property
    def created_at(self) -> str:
        """Return the UTC timestamp at which the run was created."""
        return str(self._timestamps["created_at"])

    @property
    def finished_at(self) -> str | None:
        """Return the UTC timestamp at which the run finished, if it has."""
        return self._timestamps["finished_at"]

    def mark_finished(self) -> None:
        """Record the current UTC time as the moment the run finished."""
        self._timestamps["finished_at"] = datetime.now(timezone.utc).isoformat()

    @property
    def status(self) -> str:
        """Return the overall run status derived from its stage statuses."""
        statuses = {r.status for r in self.stage_results.values()}
        if StageStatus.RUNNING in statuses:
            return "running"
        if StageStatus.FAILED in statuses:
            return "failed"
        if all(s in (StageStatus.COMPLETED, StageStatus.SKIPPED) for s in statuses):
            return "completed"
        if StageStatus.PENDING in statuses:
            return "pending"
        return "unknown"

    def to_dict(self) -> dict:
        """Return a JSON-serialisable snapshot of the run and its stages."""
        with self.lock:
            return {
                "workflow_id": self.id,
                "workflow_name": self.workflow.name,
                "work_item": self.work_item,
                "status": self.status,
                "fail_fast": self.fail_fast,
                "created_at": self.created_at,
                "finished_at": self.finished_at,
                "stages": {
                    name: {
                        "status": r.status.value,
                        "started_at": r.started_at,
                        "finished_at": r.finished_at,
                        "output": r.output,
                        "error": r.error,
                    }
                    for name, r in self.stage_results.items()
                },
            }


class WorkflowRunner:
    """Executes workflow DAGs, running independent stages in parallel.

    Parameters
    ----------
    dispatch_fn : callable(work_item, skill, agent, metadata) -> dict
        A *blocking* function that dispatches a single job and returns its
        result dict once the job finishes.
    """

    def __init__(self, dispatch_fn: Callable[..., dict]):
        self._dispatch_fn = dispatch_fn
        self._runs: dict[str, WorkflowRun] = {}
        self._lock = threading.Lock()

    def start(
        self,
        workflow: Workflow,
        work_item: str,
        fail_fast: bool = True,
    ) -> WorkflowRun:
        """Validate and begin executing a workflow. Returns immediately."""
        errors = workflow.validate()
        if errors:
            raise ValueError(f"Invalid workflow: {'; '.join(errors)}")

        run = WorkflowRun(workflow, work_item, fail_fast)
        with self._lock:
            self._runs[run.id] = run

        threading.Thread(target=self._execute, args=(run,), daemon=True).start()
        return run

    def get_run(self, workflow_id: str) -> WorkflowRun | None:
        """Return the workflow run with *workflow_id*, or None if unknown."""
        return self._runs.get(workflow_id)

    def list_runs(self) -> list[dict]:
        """Return snapshots of every workflow run started by this runner."""
        return [r.to_dict() for r in self._runs.values()]

    # ------------------------------------------------------------------

    def _execute(self, run: WorkflowRun):
        """Drive the DAG: launch stages whose deps are satisfied, wait, repeat."""
        _DagExecution(self._dispatch_fn, run).run()


class _DagExecution:
    """Scheduler state for one workflow run: launches ready stages on threads and waits for them."""

    def __init__(self, dispatch_fn: Callable[..., dict], run: WorkflowRun):
        self._dispatch_fn = dispatch_fn
        self._run = run
        # stages in dependency order, keyed by name
        self._stage_map = {s.name: s for s in topological_sort(run.workflow.stages)}

        # downstream dependents of each stage
        self._dependents: dict[str, list[str]] = defaultdict(list)
        for s in self._stage_map.values():
            for dep in s.depends_on:
                self._dependents[dep].append(s.name)

        # in-degree counter (protected by run.lock)
        self._in_degree = {name: len(s.depends_on) for name, s in self._stage_map.items()}

        self._failed = threading.Event()
        self._active_threads: list[threading.Thread] = []

    def run(self) -> None:
        """Kick off root stages, wait for every spawned stage thread, then mark the run finished."""
        run = self._run
        roots = [name for name in self._stage_map if self._in_degree[name] == 0]
        for stage_name in roots:
            t = threading.Thread(target=self._run_stage, args=(stage_name,), daemon=True)
            self._active_threads.append(t)
            t.start()

        self.wait_for_stages()
        run.mark_finished()

    def wait_for_stages(self) -> None:
        """Block until every stage thread spawned for this run has finished."""
        while True:
            with self._run.lock:
                snapshot = list(self._active_threads)
            if all(not t.is_alive() for t in snapshot):
                # Re-check in case a thread spawned another just before dying.
                with self._run.lock:
                    if len(self._active_threads) == len(snapshot):
                        break
            time.sleep(0.1)

    def _should_skip(self, stage_name: str) -> bool:
        """Return True if the stage must be skipped because of an upstream failure."""
        run = self._run
        # If a prior stage failed and we are in fail-fast mode, skip.
        if self._failed.is_set() and run.fail_fast:
            return True

        # Check that all dependencies actually completed (not failed/skipped).
        stage = self._stage_map[stage_name]
        with run.lock:
            return not all(run.stage_results[d].status == StageStatus.COMPLETED for d in stage.depends_on)

    def _upstream_outputs(self, stage: Stage) -> dict[str, Any]:
        """Collect the recorded outputs of *stage*'s dependencies."""
        run = self._run
        upstream_outputs: dict[str, Any] = {}
        with run.lock:
            for dep in stage.depends_on:
                dep_result = run.stage_results[dep]
                if dep_result.output is not None:
                    upstream_outputs[dep] = dep_result.output
        return upstream_outputs

    def _set_stage_status(self, stage_name: str, status: StageStatus) -> None:
        """Set a stage's status, stamping started_at/finished_at as appropriate."""
        now = datetime.now(timezone.utc).isoformat()
        with self._run.lock:
            result = self._run.stage_results[stage_name]
            result.status = status
            if status == StageStatus.RUNNING:
                result.started_at = now
            elif status in (StageStatus.COMPLETED, StageStatus.FAILED):
                result.finished_at = now

    def _run_stage(self, stage_name: str) -> None:
        """Run one stage (unless skipped) and then release its dependents."""
        if self._should_skip(stage_name):
            self._set_stage_status(stage_name, StageStatus.SKIPPED)
            self._unlock_dependents(stage_name)
            return

        stage = self._stage_map[stage_name]
        upstream_outputs = self._upstream_outputs(stage)
        self._set_stage_status(stage_name, StageStatus.RUNNING)
        self._dispatch_stage(stage_name, stage, upstream_outputs)
        self._unlock_dependents(stage_name)

    def _dispatch_stage(self, stage_name: str, stage: Stage, upstream_outputs: dict[str, Any]) -> None:
        """Dispatch the stage's job and record completion, or failure if the dispatch raises."""
        run = self._run
        try:
            stage_work_item = run.work_item
            if upstream_outputs:
                stage_work_item = json.dumps(
                    {
                        "work_item": run.work_item,
                        "upstream_outputs": upstream_outputs,
                    }
                )

            result = self._dispatch_fn(
                work_item=stage_work_item,
                skill=stage.skill,
                agent=stage.agent,
                metadata={
                    "workflow_id": run.id,
                    "stage": stage_name,
                },
            )
        except (
            sqlite3.Error,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
        ) as exc:
            self._set_stage_status(stage_name, StageStatus.FAILED)
            with run.lock:
                run.stage_results[stage_name].error = str(exc)
            self._failed.set()
            return

        self._set_stage_status(stage_name, StageStatus.COMPLETED)
        with run.lock:
            run.stage_results[stage_name].output = result

    def _unlock_dependents(self, stage_name: str) -> None:
        """Decrement in-degree for downstream stages; launch any that hit zero."""
        for dep_name in self._dependents.get(stage_name, []):
            launch = False
            with self._run.lock:
                self._in_degree[dep_name] -= 1
                if self._in_degree[dep_name] == 0:
                    launch = True
            if launch:
                t = threading.Thread(target=self._run_stage, args=(dep_name,), daemon=True)
                with self._run.lock:
                    self._active_threads.append(t)
                t.start()


# ------------------------------------------------------------------
# YAML loading helpers
# ------------------------------------------------------------------


def _workflow_load_errors() -> tuple[type[Exception], ...]:
    """Return the exceptions that mean a workflow file cannot be loaded.

    PyYAML is optional in the dispatcher image, so its ``YAMLError`` is added only when the
    module can be imported; without PyYAML, ``load_workflow`` raises ``ImportError`` instead.
    """
    errors: tuple[type[Exception], ...] = (
        OSError,
        ImportError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
    )
    try:
        yaml = importlib.import_module("yaml")
    except ImportError:
        return errors
    return errors + (yaml.YAMLError,)


def load_workflow(path: str) -> Workflow:
    """Load a single workflow definition from a YAML file."""
    yaml = importlib.import_module("yaml")

    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)

    stages: list[Stage] = []
    for entry in data.get("stages", []):
        stages.append(
            Stage(
                name=entry["name"],
                skill=entry["skill"],
                agent=entry.get("agent", "claude"),
                depends_on=entry.get("depends_on", []),
            )
        )

    return Workflow(name=data["name"], stages=stages)


def load_all_workflows(directory: str) -> dict[str, Workflow]:
    """Load every *.yaml / *.yml workflow file from *directory*."""
    workflows: dict[str, Workflow] = {}
    dirpath = Path(directory)
    if not dirpath.exists():
        return workflows

    for pattern in ("*.yaml", "*.yml"):
        for yaml_file in sorted(dirpath.glob(pattern)):
            try:
                wf = load_workflow(str(yaml_file))
                if wf.name not in workflows:
                    workflows[wf.name] = wf
            except _workflow_load_errors():
                log.warning("Skipping workflow file %s: failed to load", yaml_file, exc_info=True)
                continue

    return workflows
