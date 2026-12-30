"""Attach a durable execution attempt to each committed project claim."""

from __future__ import annotations

import sys
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from penguin.system.execution_context import get_current_execution_context
from penguin.system.process_owner import local_process_owner

from .persistence import append_event, write_job

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

    from penguin.project.models import Task
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = [
    "active_run",
    "begin_attempt",
    "bind_attempt",
    "claim_attempt",
    "is_local_operator",
    "record_task_transition",
    "require_local_operator",
    "settle_attempt",
]

_CURRENT: ContextVar[str | None] = ContextVar("penguin_attempt", default=None)


def active_run() -> str | None:
    """Return the server-owned attempt in this execution context."""
    return _CURRENT.get()


def is_local_operator() -> bool:
    """Exclude model turns and tool callbacks from trusted local operations."""
    from .action_execution import tracking_actions

    return (
        active_run() is None
        and not tracking_actions()
        and get_current_execution_context() is None
    )


def require_local_operator() -> None:
    """Reject worker-initiated decisions before any I/O or authorization."""
    if not is_local_operator():
        raise PermissionError("This operation requires a local operator")


def _environment_id() -> str | None:
    """Read the active lease without booting a provider in a DB transaction."""
    provider = sys.modules.get("penguin.environments.manager")
    lookup = getattr(provider, "active_environment", None)
    current = lookup() if callable(lookup) else None
    return current.environment_id if current else None


@contextmanager
def bind_attempt(run_id: str) -> Iterator[None]:
    """Preserve the parent of a nested attempt across asynchronous calls."""
    token = _CURRENT.set(run_id)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def begin_attempt(
    db: sqlite3.Connection,
    task: Task,
    *,
    claimed: bool,
    kind: str = "task_execution",
) -> RuntimeJobRecord:
    """Allocate one generation under the same writer lock as the task claim."""
    from penguin.project.runtime_jobs import build_runtime_job_record

    now = datetime.now(timezone.utc).isoformat()
    context = get_current_execution_context()
    transition = task.transition_history[-1] if claimed else None
    prior = db.execute(
        "SELECT job_id,attempt_number FROM runtime_jobs WHERE task_id=? AND kind=? "
        "ORDER BY attempt_number DESC, rowid DESC LIMIT 1",
        (task.id, kind),
    ).fetchone()
    parent = active_run()
    if (
        parent
        and not db.execute(
            "SELECT 1 FROM runtime_jobs WHERE job_id=?", (parent,)
        ).fetchone()
    ):
        parent = None
    run = build_runtime_job_record(
        job_id=f"run_{uuid.uuid4().hex}",
        kind=kind,
        task_id=task.id,
        project_id=task.project_id,
        session_id=context.session_id if context else None,
        agent_id=context.agent_id if context else None,
        environment_id=_environment_id(),
        started_at=now,
        updated_at=now,
        heartbeat_at=now,
        status="running",
        parent_run_id=parent or (prior["job_id"] if prior else None),
        attempt_number=prior["attempt_number"] + 1 if prior else 1,
        timeout_seconds=int(task.budget_minutes * 60) if task.budget_minutes else None,
        claim_id=transition.user_id if transition else None,
        claim_started_at=transition.timestamp if transition else None,
        process_owner=local_process_owner(),
    )
    write_job(db, run)
    return run


def claim_attempt(
    db: sqlite3.Connection, storage: ProjectStorage, task_id: str
) -> RuntimeJobRecord | None:
    """Match the persisted generation, even when two claims reuse a worker ID."""
    row = db.execute(
        """SELECT r.* FROM runtime_jobs r
        JOIN state_transitions t ON t.task_id = r.task_id
            AND t.user_id IS r.claim_id AND t.timestamp = r.claim_started_at
        WHERE r.task_id = ? AND t.to_state = 'running'
          AND t.id = (SELECT MAX(id) FROM state_transitions WHERE task_id = ?)
        ORDER BY r.rowid DESC LIMIT 1""",
        (task_id, task_id),
    ).fetchone()
    return storage._row_to_runtime_job(row) if row else None


def settle_attempt(
    db: sqlite3.Connection,
    run: RuntimeJobRecord,
    status: str,
    reason: str | None = None,
    *,
    timestamp: str | None = None,
) -> bool:
    """Settle once. Waiting for a user's answer leaves the attempt resumable."""
    now = timestamp or datetime.now(timezone.utc).isoformat()
    return write_job(
        db,
        replace(
            run,
            updated_at=now,
            finished_at=None if status == "waiting_input" else now,
            status=status,
            status_reason=reason,
        ),
    )


def record_task_transition(
    db: sqlite3.Connection, storage: ProjectStorage, task: Task, previous: str
) -> None:
    """Synchronize project state with its exact attempt before rewriting history."""
    status = task.status.value
    if previous == status:
        return
    if status == "running" and task.transition_history:
        begin_attempt(db, task, claimed=True)
        return
    if previous != "running":
        return
    run = claim_attempt(db, storage, task.id)
    if run is None:
        return
    if run.status_reason == "awaiting_verification":
        if status != "pending_review":
            from .actions import close_actions

            close_actions(db, run.job_id, "cancelled", task.updated_at)
        db.execute("DELETE FROM verification_submissions WHERE run_id=?", (run.job_id,))
    if status == "pending_review" and (
        run.cancel_requested or run.status not in {"running", "completed", "succeeded"}
    ):
        from penguin.project.exceptions import StateTransitionError

        raise StateTransitionError(
            "Run cannot submit a review from its current status",
            previous,
            status,
            task.id,
        )
    outcome = {
        "active": ("cancelled", "claim_released"),
        "failed": ("failed", "execution_failed"),
        "cancelled": ("cancelled", "task_cancelled"),
        "pending_review": ("completed", "review_requested"),
        "completed": ("completed", "review_approved"),
    }.get(status)
    if outcome:
        settle_attempt(db, run, *outcome)
        append_event(
            db,
            run.job_id,
            f"task.{status}",
            run.status if run.terminal else outcome[0],
            datetime.now(timezone.utc).isoformat(),
            outcome[1],
        )
