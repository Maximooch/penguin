"""Retain completed claims pending an operator-run check across process exits."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .attempts import claim_attempt, require_local_operator, settle_attempt
from .persistence import append_event

if TYPE_CHECKING:
    from penguin.project.manager import ProjectManager
    from penguin.project.models import Task
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = ["await_verification", "submit_verified_run"]


def await_verification(
    storage: ProjectStorage,
    task: Task,
    claim: RuntimeJobRecord,
    executor_id: str,
    task_prompt: str | None,
    response: str,
    context: dict[str, Any],
) -> None:
    """Settle execution and save the original submission in a single transaction."""
    from penguin.project.exceptions import StateTransitionError

    request = json.dumps(
        {
            "executor_id": executor_id,
            "task_prompt": task_prompt,
            "response": response,
            "context": {**context, "run_id": claim.job_id},
        },
        allow_nan=False,
    )
    if len(request.encode()) > 2 * 1024 * 1024:
        raise ValueError("Verification request exceeds the size limit")
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        current = claim_attempt(db, storage, task.id)
        if (
            current
            and current.job_id == claim.job_id
            and current.status_reason == "awaiting_verification"
        ):
            return
        if (
            not current
            or current.job_id != claim.job_id
            or current.status != "running"
            or current.cancel_requested
            or not db.execute(
                "SELECT 1 FROM tasks WHERE id=? AND status='running' AND updated_at=?",
                (task.id, task.updated_at),
            ).fetchone()
        ):
            raise StateTransitionError(
                "Lost claim before verification", "running", "pending_review", task.id
            )
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT INTO verification_submissions VALUES(?,?,?)",
            (claim.job_id, task.id, request),
        )
        settle_attempt(db, current, "completed", "awaiting_verification", timestamp=now)
        append_event(db, claim.job_id, "acceptance.requested", "completed", now)
        db.commit()


def submit_verified_run(manager: ProjectManager, run_id: str) -> Task:
    """Submit an independently verified result. Never launch the worker again."""
    require_local_operator()
    outcome = manager.runs.completion(run_id)
    if not outcome or outcome.acceptance.status != "verified":
        raise ValueError("Current verified evidence is required for submission")
    with manager.storage._get_connection() as db:
        row = db.execute(
            """SELECT r.kind, r.task_id, r.claim_id, s.request_json
               FROM runtime_jobs r LEFT JOIN verification_submissions s
               ON s.run_id=r.job_id AND s.task_id=r.task_id
               WHERE r.job_id=? AND r.status IN ('completed','succeeded')
                 AND NOT EXISTS (SELECT 1 FROM run_reviews WHERE run_id=r.job_id)""",
            (run_id,),
        ).fetchone()
    if not row or (not row["request_json"] and row["kind"] != "runmode_task"):
        raise ValueError("No completed submission is waiting for this Run")
    request = json.loads(row["request_json"] or "{}")
    return manager.mark_task_execution_ready_for_review(
        row["task_id"],
        executor_id=request.get("executor_id", "runmode"),
        response=request.get("response", ""),
        task_prompt=request.get("task_prompt"),
        claim_id=row["claim_id"],
        context={**request.get("context", {}), "run_id": run_id},
    )
