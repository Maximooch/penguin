"""Atomic workflow snapshots, Run history and replayable progress in projects.db."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.project.runtime_jobs import RuntimeJobRecord
from penguin.runtime.persistence import write_job
from penguin.system.process_owner import local_process_owner, owner_has_exited

from . import transitions
from .records import WorkflowSnapshot, new_workflow
from .schema import WorkflowError, read_json, utcnow
from .validation import validate_plan

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from datetime import datetime

    from penguin.project.storage import ProjectStorage

    from .schema import DynamicLimits, WorkflowPlan

__all__ = ["WorkflowNotFound", "WorkflowStore"]

_LIMIT = 4 * 1024 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS dynamic_workflows (
    workflow_id TEXT PRIMARY KEY, actor TEXT NOT NULL, digest TEXT NOT NULL,
    status TEXT NOT NULL, snapshot TEXT NOT NULL, updated_at TEXT NOT NULL,
    lease TEXT, owner TEXT
);
CREATE INDEX IF NOT EXISTS dynamic_recent ON dynamic_workflows(actor,updated_at DESC);
CREATE TABLE IF NOT EXISTS dynamic_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, workflow_id TEXT NOT NULL,
    at TEXT NOT NULL, type TEXT NOT NULL, status TEXT NOT NULL,
    step_id TEXT, run_id TEXT, artifact_id TEXT
);
CREATE INDEX IF NOT EXISTS dynamic_stream ON dynamic_events(workflow_id,sequence);
"""


class WorkflowNotFound(WorkflowError):
    """Missing and inaccessible IDs have the same public response."""


def _load(row: sqlite3.Row | None) -> WorkflowSnapshot:
    if row is None:
        raise WorkflowNotFound("Workflow not found")
    state = read_json(WorkflowSnapshot, row["snapshot"], limit=_LIMIT)
    if (
        state.plan.digest != row["digest"]
        or state.plan.workflow_id != row["workflow_id"]
        or state.plan.created_by != row["actor"]
        or state.status != row["status"]
    ):
        raise WorkflowError("Workflow integrity check failed")
    return state


def _membership(db: sqlite3.Connection, plan: WorkflowPlan) -> None:
    if not db.execute(
        "SELECT 1 FROM projects WHERE id=? AND status='active'", (plan.project_id,)
    ).fetchone():
        raise WorkflowError("Active project not found")
    if (
        plan.task_id
        and not db.execute(
            "SELECT 1 FROM tasks WHERE id=? AND project_id=?",
            (plan.task_id, plan.project_id),
        ).fetchone()
    ):
        raise WorkflowError("Task does not belong to the selected project")


def _mirror(
    db: sqlite3.Connection,
    prior: WorkflowSnapshot | None,
    state: WorkflowSnapshot,
    owner: dict[str, Any] | None,
) -> None:
    plan = state.plan
    now = state.updated_at.isoformat()

    def event(
        name: str,
        status: str,
        *,
        step_id: str | None = None,
        run_id: str | None = None,
        artifact_id: str | None = None,
    ) -> None:
        db.execute(
            "INSERT INTO dynamic_events(workflow_id,at,type,status,"
            "step_id,run_id,artifact_id) "
            "VALUES(?,?,?,?,?,?,?)",
            (plan.workflow_id, now, name, status, step_id, run_id, artifact_id),
        )

    if not write_job(
        db,
        RuntimeJobRecord(
            job_id=plan.workflow_id,
            kind="dynamic_workflow",
            status=state.status,
            project_id=plan.project_id,
            task_id=plan.task_id,
            session_id=plan.source_session_id,
            started_at=plan.created_at.isoformat(),
            heartbeat_at=now if owner else None,
            updated_at=now,
            finished_at=now if state.terminal else None,
            status_reason=state.reason,
        ),
    ):
        raise WorkflowError("Workflow Run is already terminal")
    if prior is None:
        event("workflow.plan.created", state.status)
        event("workflow.approval.required", state.status)
    else:
        if prior.approval != state.approval:
            event("workflow.approval.granted", state.status)
        if prior.feedback != state.feedback and state.feedback:
            event("workflow.feedback", state.status)
        if prior.status != state.status:
            event(f"workflow.{state.status}", state.status)
    old = {run.run_id: run for run in prior.runs} if prior else {}
    for run in state.runs:
        previous = old.get(run.run_id)
        if previous == run:
            continue
        if previous is None or previous.status != run.status:
            if (
                run.status == "ready"
                and run.attempt == 1
                and plan.by_id[run.step_id].kind == "synthesize"
            ):
                event("workflow.verification.completed", state.status)
            event(
                f"workflow.step.{run.status}",
                run.status,
                step_id=run.step_id,
                run_id=run.run_id,
            )
        if not run.started_at:
            continue
        if previous is not None and not previous.child_task_id and run.child_task_id:
            event(
                "workflow.step.admitted",
                run.status,
                step_id=run.step_id,
                run_id=run.run_id,
            )
            db.execute(
                "UPDATE runtime_jobs SET session_id=? WHERE job_id=? "
                "AND session_id IS NULL "
                "AND parent_run_id=? AND kind='dynamic_workflow_step'",
                (run.session_id, run.run_id, plan.workflow_id),
            )
        if not write_job(
            db,
            RuntimeJobRecord(
                job_id=run.run_id,
                kind="dynamic_workflow_step",
                # These attempts are finished. Feedback or operator recovery
                # creates a fresh attempt instead of reopening a child Run.
                status={"interrupted": "stale", "waiting_input": "skipped"}.get(
                    run.status, run.status
                ),
                project_id=plan.project_id,
                task_id=plan.task_id,
                parent_run_id=plan.workflow_id,
                session_id=run.session_id,
                agent_id=run.agent_id,
                attempt_number=run.attempt,
                started_at=run.started_at.isoformat(),
                updated_at=now,
                finished_at=run.finished_at.isoformat() if run.finished_at else None,
                status_reason=run.reason
                or ("waiting_input" if run.status == "waiting_input" else None),
            ),
        ):
            raise WorkflowError("Step Run is already terminal")
        if run.artifact_id:
            event(
                "workflow.artifact.created",
                run.status,
                step_id=run.step_id,
                run_id=run.run_id,
                artifact_id=run.artifact_id,
            )


class WorkflowStore:
    """Serialize each decision with the exact evidence and Run state it commits."""

    def __init__(
        self,
        storage: ProjectStorage,
        limits: DynamicLimits,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.storage = storage
        self.limits = limits
        self.clock = clock
        with storage._get_connection() as db:
            db.executescript(_SCHEMA)

    @staticmethod
    def _row(db: sqlite3.Connection, workflow_id: str, actor: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM dynamic_workflows WHERE workflow_id=? AND actor=?",
            (workflow_id, actor),
        ).fetchone()
        if not row:
            raise WorkflowNotFound("Workflow not found")
        return row

    def _save(
        self,
        db: sqlite3.Connection,
        previous: WorkflowSnapshot | None,
        state: WorkflowSnapshot,
        lease: str | None,
    ) -> WorkflowSnapshot:
        if previous is not None and previous.plan != state.plan:
            raise WorkflowError("An approved plan cannot be replaced")
        if not state.active and state.status != "running":
            lease = None
        state = state.model_copy(update={"updated_at": self.clock()})
        serialized = state.model_dump_json()
        read_json(WorkflowSnapshot, serialized, limit=_LIMIT)
        owner = None
        if lease:
            # A pause/cancel signal may come from a different process.
            # Preserve the executor's owner, never the signalling process.
            assigned = db.execute(
                "SELECT owner FROM dynamic_workflows WHERE workflow_id=? AND lease=?",
                (state.plan.workflow_id, lease),
            ).fetchone()
            owner = json.loads(assigned["owner"]) if assigned else local_process_owner()
        db.execute(
            """INSERT INTO dynamic_workflows
            (workflow_id,actor,digest,status,snapshot,updated_at,lease,owner)
            VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(workflow_id) DO UPDATE SET
            status=excluded.status,snapshot=excluded.snapshot,
            updated_at=excluded.updated_at,lease=excluded.lease,owner=excluded.owner""",
            (
                state.plan.workflow_id,
                state.plan.created_by,
                state.plan.digest,
                state.status,
                serialized,
                state.updated_at.isoformat(),
                lease,
                json.dumps(owner) if owner else None,
            ),
        )
        _mirror(db, previous, state, owner)
        db.commit()
        return state

    def create(self, plan: WorkflowPlan) -> WorkflowSnapshot:
        """Validate membership and write only an unapproved initial graph."""
        validate_plan(plan, self.limits)
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _membership(db, plan)
            if db.execute(
                "SELECT 1 FROM runtime_jobs WHERE job_id=?", (plan.workflow_id,)
            ).fetchone():
                raise WorkflowError("Workflow already exists")
            return self._save(db, None, new_workflow(plan), None)

    def get(self, workflow_id: str, actor: str) -> WorkflowSnapshot:
        """Only the creator can inspect a plan, evidence or report."""
        with self.storage._get_connection() as db:
            return _load(self._row(db, workflow_id, actor))

    def execution_status(self, workflow_id: str, actor: str, lease: str) -> str:
        """Observe stop requests without locking writers or loading all artifacts."""
        with self.storage._get_connection() as db:
            row = db.execute(
                "SELECT status FROM dynamic_workflows "
                "WHERE workflow_id=? AND actor=? AND lease=?",
                (workflow_id, actor, lease),
            ).fetchone()
            if not lease or row is None:
                raise WorkflowError("Workflow ownership changed")
            return row["status"]

    def has_owner(self, workflow_id: str, actor: str) -> bool:
        """Determine whether more events can arrive without loading artifacts."""
        with self.storage._get_connection() as db:
            row = db.execute(
                "SELECT lease IS NOT NULL FROM dynamic_workflows "
                "WHERE workflow_id=? AND actor=?",
                (workflow_id, actor),
            ).fetchone()
            if row is None:
                raise WorkflowNotFound("Workflow not found")
            return bool(row[0])

    def list(self, actor: str, limit: int = 50) -> list[dict[str, Any]]:
        """List recent statuses for one operator."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise WorkflowError("Expected a page size between 1 and 100")
        with self.storage._get_connection() as db:
            return [
                _load(row).public(detail=False)
                for row in db.execute(
                    "SELECT * FROM dynamic_workflows WHERE actor=? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (actor, limit),
                )
            ]

    def events(
        self, workflow_id: str, actor: str, after: int = 0
    ) -> list[dict[str, Any]]:
        """Return a bounded page ordered by an opaque durable event cursor."""
        if type(after) is not int or not 0 <= after < 2**63:
            raise WorkflowError("Invalid workflow event cursor")
        with self.storage._get_connection() as db:
            db.execute("BEGIN")
            if not db.execute(
                "SELECT 1 FROM dynamic_workflows WHERE workflow_id=? AND actor=?",
                (workflow_id, actor),
            ).fetchone():
                raise WorkflowNotFound("Workflow not found")
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM dynamic_events WHERE workflow_id=? AND sequence>? "
                    "ORDER BY sequence LIMIT 128",
                    (workflow_id, after),
                )
            ]

    def acquire(
        self,
        workflow_id: str,
        actor: str,
        digest: str,
        *,
        resume: bool = False,
    ) -> tuple[WorkflowSnapshot, str]:
        """Commit explicit approval and assign one process-local executor."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, workflow_id, actor)
            if row["lease"] is not None:
                raise WorkflowError("Workflow still has a live or uncertain owner")
            state = _load(row)
            validate_plan(state.plan, self.limits)
            _membership(db, state.plan)
            updated = transitions.activate(
                state, self.clock(), actor=actor, digest=digest, resume=resume
            )
            lease = uuid4().hex
            return self._save(db, state, updated, lease), lease

    def signal(
        self, workflow_id: str, actor: str, action: str, feedback: str | None = None
    ) -> WorkflowSnapshot:
        """Persist operator signals independently of the executing process."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, workflow_id, actor)
            state = _load(row)
            updated = transitions.signal(state, self.clock(), action, feedback)
            if updated == state:
                return state
            return self._save(db, state, updated, row["lease"])

    def update(
        self,
        workflow_id: str,
        actor: str,
        lease: str,
        operation: Callable[[WorkflowSnapshot, datetime], WorkflowSnapshot],
    ) -> WorkflowSnapshot:
        """Apply one pure transition while holding the SQLite writer lock."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, workflow_id, actor)
            if not lease or row["lease"] != lease:
                raise WorkflowError("Workflow ownership changed")
            state = _load(row)
            updated = operation(state, self.clock())
            if updated == state:
                return state
            return self._save(db, state, updated, lease)

    def recover(self, workflow_id: str, actor: str) -> WorkflowSnapshot:
        """Only a confirmed dead process can lose a lease. Never dispatch on read."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, workflow_id, actor)
            state = _load(row)
            if row["lease"] and owner_has_exited(json.loads(row["owner"])):
                return self._save(
                    db, state, transitions.interrupt(state, self.clock()), None
                )
            return state
