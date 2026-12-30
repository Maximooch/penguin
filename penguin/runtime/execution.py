"""Run execution around existing project and RunMode operations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

from penguin.project.exceptions import TaskError, ValidationError

from .attempts import (
    active_run,
    begin_attempt,
    bind_attempt,
    claim_attempt,
    settle_attempt,
)
from .clarifications import ClarificationConflict, resume_question
from .lifecycle import Decision, LifecyclePolicy
from .lifecycle.decisions import remaining_budget
from .time_limits import invocation_expired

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
    "observe_attempt",
    "ready_for_review",
]

_T = TypeVar("_T")


class RunStopped(RuntimeError):
    """Cooperative execution stopped before an operation could be submitted."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        super().__init__(decision.reason)


def _begin(
    manager: ProjectManager,
    task: Task,
    resume: str | None,
    answer_version: str | None,
) -> RuntimeJobRecord:
    storage = manager.storage
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if answer_version is None:
            row = db.execute(
                "SELECT * FROM tasks WHERE id=? AND project_id IS ? AND updated_at=? "
                "AND status IN ('active','running') AND phase != 'blocked'",
                (task.id, task.project_id, task.updated_at),
            ).fetchone()
            if row is None or storage.one_shot_active(db, task.id):
                raise RunStopped(Decision("failed", "task_unavailable"))
            current = storage._row_to_task(row)
            if (
                claim_attempt(db, storage, task.id)
                or manager._waiting_for_answer(current)
                or manager.get_unsatisfied_dependencies(
                    current, storage.dependency_tasks(db, current)
                )
            ):
                raise RunStopped(Decision("failed", "task_unavailable"))
        if answer_version is not None:
            try:
                run = resume_question(db, storage, task, resume, answer_version)
            except ClarificationConflict as exc:
                raise RunStopped(Decision("failed", str(exc))) from exc
            except (
                TaskError,
                ValidationError,
                ValueError,
                TypeError,
                OverflowError,
            ) as exc:
                raise RunStopped(Decision("failed", "invalid_clarification")) from exc
        elif resume:
            raise RunStopped(Decision("failed", "clarification_already_settled"))
        else:
            run = begin_attempt(db, task, claimed=False, kind="runmode_task")
        db.commit()
        return run


@dataclass
class _Observation:
    """A late question callback must never finish a newly resumed attempt."""

    generation: int | None = None
    deadline: float | None = None

    def expired(self) -> bool:
        return self.deadline is not None and monotonic() >= self.deadline


def _checkpoint(
    storage: ProjectStorage,
    run_id: str,
    policy: LifecyclePolicy,
    observed: _Observation,
) -> Decision | float:
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
        ).fetchone()
        if not row:
            return Decision("failed", "lost_run")
        run = storage._row_to_runtime_job(row)
        first = observed.generation is None
        if first:
            observed.generation = run.resume_generation
        elif observed.generation != run.resume_generation:
            return Decision("waiting_input", "clarification_already_answered")
        if not first and run.status == "waiting_input":
            return policy.heartbeat_seconds
        if run.terminal or run.status == "waiting_input":
            return Decision(run.status, "lost_run")
        if run.cancel_requested:
            return Decision("cancelled", "cancel_requested")
        now = datetime.now(timezone.utc)
        if first and (left := remaining_budget(run, policy, now)) is not None:
            observed.deadline = monotonic() + left
        if observed.expired():
            return Decision("timed_out", "execution_deadline")
        db.execute(
            "UPDATE runtime_jobs SET heartbeat_at=?, updated_at=? WHERE job_id=?",
            (now.isoformat(), now.isoformat(), run_id),
        )
        db.commit()
    if observed.deadline is None:
        return policy.heartbeat_seconds
    return min(policy.heartbeat_seconds, max(0.0, observed.deadline - monotonic()))


def _finish(
    storage: ProjectStorage,
    run_id: str,
    outcome: Decision,
    observed: _Observation | None = None,
) -> None:
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
        ).fetchone()
        if row is None:
            return
        run = storage._row_to_runtime_job(row)
        if run.status == "waiting_input" or (
            observed is not None
            and observed.generation is not None
            and observed.generation != run.resume_generation
        ):
            return
        settle_attempt(db, run, outcome.status, outcome.reason)
        db.commit()


def ready_for_review(result: dict[str, Any]) -> bool:
    """Only accept an explicit, successful finish with no conflicting outcome."""
    return (
        result.get("status") == "pending_review"
        and result.get("finish_status") == "done"
        and not result.get("error")
        and result.get("completion_type")
        not in ("clarification_needed", "emergency_stop")
    )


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


async def observe_attempt(
    storage: ProjectStorage,
    run_id: str,
    operation: Callable[[], Coroutine[Any, Any, _T]],
    *,
    policy: LifecyclePolicy = LifecyclePolicy(),
    complete: bool = False,
) -> _T:
    """Keep a heartbeat while the owning operation executes, draining on exit."""
    worker: asyncio.Task[_T] | None = None
    observed = _Observation()
    try:
        with bind_attempt(run_id):
            while True:
                checkpoint = await asyncio.to_thread(
                    _checkpoint, storage, run_id, policy, observed
                )
                if isinstance(checkpoint, Decision):
                    raise RunStopped(checkpoint)
                if worker is None:
                    worker = asyncio.create_task(operation())
                done, _ = await asyncio.wait({worker}, timeout=checkpoint)
                if done:
                    result = worker.result()
                    if observed.expired() and _result(result).status != "waiting_input":
                        raise RunStopped(Decision("timed_out", "execution_deadline"))
                    break
    except BaseException as exc:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        if isinstance(exc, RunStopped):
            outcome = exc.decision
        elif isinstance(exc, asyncio.CancelledError) and invocation_expired():
            outcome = Decision("timed_out", "execution_deadline")
        elif isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            outcome = Decision("cancelled", "executor_stopped")
        else:
            outcome = Decision("failed", "execution_failed")
        if complete or isinstance(exc, RunStopped) or outcome.status == "timed_out":
            await asyncio.to_thread(_finish, storage, run_id, outcome, observed)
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
        await asyncio.to_thread(_finish, storage, run_id, outcome, observed)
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
        asyncio.to_thread(_begin, manager, task, resume, answer_version)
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
            Decision("timed_out", "execution_deadline")
            if invocation_expired()
            else Decision("cancelled", "executor_stopped"),
            _Observation(opened.resume_generation),
        )
        if opened.claim_id:
            await asyncio.to_thread(
                manager.release_task_claim,
                task.id,
                opened.claim_id,
                failed=True,
                expected_resume_generation=opened.resume_generation,
            )
        raise
    resumed_claim = bool(answer_version and run.claim_id)
    try:
        result = await observe_attempt(
            manager.storage,
            run.job_id,
            operation,
            policy=policy,
            complete=not resumed_claim,
        )
        if resumed_claim and ready_for_review(result):
            from .evidence import observed_changes

            try:
                await manager.mark_task_execution_ready_for_review_async(
                    task.id,
                    executor_id="runmode",
                    response=result.get("message") or "",
                    context=observed_changes(result),
                    claim_id=run.claim_id,
                )
            except (TaskError, ValidationError) as exc:
                raise RunStopped(Decision("failed", "review_rejected")) from exc
        elif resumed_claim and result.get("status") in (
            "pending_review",
            "completed",
            "success",
            "succeeded",
        ):
            raise RunStopped(Decision("failed", "unfinished_execution"))
    except asyncio.CancelledError:
        if resumed_claim:
            await asyncio.to_thread(
                _finish,
                manager.storage,
                run.job_id,
                Decision("cancelled", "executor_stopped"),
                _Observation(run.resume_generation),
            )
        raise
    except RunStopped as exc:
        return {
            "status": exc.decision.status,
            "completion_type": exc.decision.status,
            "message": exc.decision.reason,
            "run_id": run.job_id,
        }
    finally:
        if resumed_claim:
            # A new question or a submitted review has already settled the
            # worker's ownership. Interrupted attempts must not silently retry.
            await asyncio.to_thread(
                manager.release_task_claim,
                task.id,
                run.claim_id,
                failed=True,
                expected_resume_generation=run.resume_generation,
            )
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
