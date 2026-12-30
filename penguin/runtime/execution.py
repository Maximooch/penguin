"""Run execution around existing project and RunMode operations."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypeVar

from penguin.system.process_owner import local_process_owner

from .action_execution import action_scope
from .actions import ActionBlocked, action_hold
from .attempts import (
    active_run,
    begin_attempt,
    bind_attempt,
    claim_attempt,
    settle_attempt,
)
from .lifecycle import Decision, LifecyclePolicy, evaluate_run_timeout
from .lifecycle.decisions import next_heartbeat
from .persistence import write_job

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from penguin.project.manager import ProjectManager
    from penguin.project.models import Task
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = [
    "RunStopped",
    "execute_attempt",
    "execute_claim",
    "monitor_attempt",
    "observe_attempt",
]

_T = TypeVar("_T")


class RunStopped(RuntimeError):
    """Cooperative execution stopped before an operation could be submitted."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        super().__init__(decision.reason)


def _begin(
    storage: ProjectStorage,
    task: Task,
    resume: str | None,
    answer_version: str | None,
) -> RuntimeJobRecord:
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if action_hold(db, f"task:{task.id}", current_run=resume):
            raise RunStopped(Decision("interrupted", "action_requires_review"))
        if db.execute(
            "SELECT 1 FROM verification_submissions WHERE task_id=?", (task.id,)
        ).fetchone():
            raise RunStopped(Decision("interrupted", "awaiting_verification"))
        if answer_version is not None:
            changed = db.execute(
                "UPDATE tasks SET metadata=?, updated_at=? WHERE id=? AND updated_at=? "
                "AND status IN ('active', 'running')",
                (json.dumps(task.metadata), task.updated_at, task.id, answer_version),
            )
            if changed.rowcount != 1:
                raise RunStopped(Decision("failed", "clarification_already_settled"))
        if resume:
            now = datetime.now(timezone.utc).isoformat()
            row = db.execute(
                "SELECT * FROM runtime_jobs WHERE job_id=? AND task_id=? "
                "AND status='waiting_input' AND cancel_requested=0",
                (resume, task.id),
            ).fetchone()
            if row is None or answer_version is None:
                raise RunStopped(Decision("failed", "clarification_already_settled"))
            if row["claim_started_at"]:
                owned = claim_attempt(db, storage, task.id)
                if not owned or owned.job_id != resume:
                    raise RunStopped(Decision("failed", "claim_lost"))
            run = replace(
                storage._row_to_runtime_job(row),
                status="running",
                status_reason="clarification_answered",
                heartbeat_at=now,
                updated_at=now,
                process_owner=local_process_owner(),
            )
            db.execute(
                "UPDATE runtime_jobs SET process_owner=? WHERE job_id=?",
                (json.dumps(run.process_owner), resume),
            )
            write_job(db, run)
        else:
            run = begin_attempt(db, task, claimed=False, kind="runmode_task")
        db.commit()
        return run


def _checkpoint(
    storage: ProjectStorage,
    run_id: str,
    policy: LifecyclePolicy,
    clock: Callable[[], datetime] | None = None,
) -> Decision | float:
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
        ).fetchone()
        if not row:
            return Decision("failed", "lost_run")
        run = storage._row_to_runtime_job(row)
        if run.terminal or run.status == "waiting_input":
            return Decision(run.status, "lost_run")
        if run.cancel_requested:
            return Decision("cancelled", "cancel_requested")
        now = clock() if clock is not None else datetime.now(timezone.utc)
        timeout = evaluate_run_timeout(run, policy, now)
        if timeout:
            return timeout
        db.execute(
            "UPDATE runtime_jobs SET heartbeat_at=?, updated_at=? WHERE job_id=?",
            (now.isoformat(), now.isoformat(), run_id),
        )
        db.commit()
    return next_heartbeat(run, policy, now)


def _finish(storage: ProjectStorage, run_id: str, outcome: Decision) -> None:
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
        ).fetchone()
        if row is None:
            return
        run = storage._row_to_runtime_job(row)
        if run.status == "waiting_input":
            return
        settle_attempt(db, run, outcome.status, outcome.reason)
        db.commit()


def _result(value: Any) -> Decision:
    if not isinstance(value, dict):
        return Decision("failed", "missing_result")
    status = value.get("status")
    finish = value.get("finish_status")
    if not isinstance(status, str) or (
        finish is not None and not isinstance(finish, str)
    ):
        return Decision("failed", "invalid_result")
    if status in {"waiting_input", "clarification_needed", "needs_input"}:
        return Decision("waiting_input", "clarification_requested")
    if status in {"interrupted", "cancelled", "stopped", "canceled"}:
        return Decision("cancelled", "executor_stopped")
    if status in {"timeout", "timed_out"}:
        return Decision("timed_out", "execution_deadline")
    if value.get("error") or finish not in {None, "done"}:
        return Decision("failed", "unfinished_execution")
    if status == "pending_review":
        return Decision("pending_review", "review_requested")
    if status in {"completed", "success", "succeeded"}:
        return Decision("completed", "execution_succeeded")
    return Decision("failed", "unfinished_execution")


async def monitor_attempt(
    storage: ProjectStorage,
    run_id: str,
    operation: Callable[[], Coroutine[Any, Any, _T]],
    *,
    policy: LifecyclePolicy = LifecyclePolicy(),
    clock: Callable[[], datetime] | None = None,
) -> _T:
    """Bind an attempt and observe stop requests. The caller owns settlement."""

    async def tracked_operation() -> _T:
        try:
            async with action_scope(storage, run_id):
                return await operation()
        except ActionBlocked as exc:
            record = await asyncio.to_thread(storage.get_runtime_job, run_id)
            if record and record.cancel_requested:
                raise RunStopped(Decision("cancelled", "cancel_requested")) from exc
            raise RunStopped(Decision("interrupted", str(exc))) from exc

    worker: asyncio.Task[_T] | None = None
    try:
        with bind_attempt(run_id):
            while True:
                checkpoint = await asyncio.to_thread(
                    _checkpoint, storage, run_id, policy, clock
                )
                if isinstance(checkpoint, Decision):
                    raise RunStopped(checkpoint)
                if worker is None:
                    worker = asyncio.create_task(tracked_operation())
                done, _ = await asyncio.wait({worker}, timeout=checkpoint)
                if done:
                    return worker.result()
    finally:
        if worker is not None:
            if not worker.done():
                worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


async def observe_attempt(
    storage: ProjectStorage,
    run_id: str,
    operation: Callable[[], Coroutine[Any, Any, _T]],
    *,
    policy: LifecyclePolicy = LifecyclePolicy(),
    complete: bool = False,
) -> _T:
    """Keep a heartbeat while the owning operation executes, draining on exit."""
    try:
        result = await monitor_attempt(storage, run_id, operation, policy=policy)
    except BaseException as exc:
        if isinstance(exc, RunStopped):
            outcome = exc.decision
        elif isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            outcome = Decision("cancelled", "executor_stopped")
        else:
            outcome = Decision("failed", "execution_failed")
        if (complete or isinstance(exc, RunStopped)) and (
            outcome.reason != "lost_action_owner"
        ):
            await asyncio.to_thread(_finish, storage, run_id, outcome)
        raise
    outcome = _result(result)
    if (
        complete
        or outcome.status == "waiting_input"
        or (
            isinstance(result, dict)
            and result.get("status")
            and outcome.status in {"failed", "timed_out", "cancelled"}
        )
    ):
        await asyncio.to_thread(_finish, storage, run_id, outcome)
    return result


async def execute_attempt(
    manager: ProjectManager,
    task: Task | None,
    operation: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
    *,
    resume: str | None = None,
    answer_version: str | None = None,
    policy: LifecyclePolicy = LifecyclePolicy(),
) -> dict[str, Any]:
    """Track one-shot RunMode attempts without approving or changing task status."""
    from penguin.project.manager import ProjectManager

    if task is None or not isinstance(manager, ProjectManager):
        return await operation()
    if not answer_version and (parent := active_run()):
        record = await asyncio.to_thread(manager.get_runtime_job, parent)
        if record and record.task_id == task.id and record.claim_started_at:
            return {**await operation(), "run_id": parent}
    opening = asyncio.create_task(
        asyncio.to_thread(_begin, manager.storage, task, resume, answer_version)
    )
    try:
        run = await asyncio.shield(opening)
    except RunStopped as exc:
        return {
            "status": "error",
            "completion_type": "error",
            "message": exc.decision.reason,
        }
    except asyncio.CancelledError:
        opened = await opening
        await asyncio.to_thread(
            _finish,
            manager.storage,
            opened.job_id,
            Decision("cancelled", "executor_stopped"),
        )
        raise
    try:
        result = await observe_attempt(
            manager.storage, run.job_id, operation, policy=policy, complete=True
        )
    except RunStopped as exc:
        return {
            "status": exc.decision.status,
            "completion_type": exc.decision.status,
            "message": exc.decision.reason,
            "run_id": run.job_id,
        }
    return {**result, "run_id": run.job_id}


def _current_claim(
    storage: ProjectStorage, task_id: str, owner: str
) -> RuntimeJobRecord:
    with storage._get_connection() as db:
        run = claim_attempt(db, storage, task_id)
        if not run or run.claim_id != owner:
            raise RunStopped(Decision("failed", "claim_lost"))
        return run


async def execute_claim(
    manager: ProjectManager,
    task_id: str,
    owner: str | None,
    operation: Callable[[], Coroutine[Any, Any, _T]],
) -> _T:
    """Track activity within a claim whose outcome belongs to ProjectManager."""
    if not owner:
        return await operation()
    run = await asyncio.to_thread(_current_claim, manager.storage, task_id, owner)
    return await observe_attempt(manager.storage, run.job_id, operation)
