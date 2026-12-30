"""Repair interrupted local attempts without redispatching model or tool work."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from penguin.system.process_owner import owner_has_exited

from .actions import action_hold
from .attempts import claim_attempt, settle_attempt
from .evidence import list_evidence
from .lifecycle import (
    Evidence,
    LifecyclePolicy,
    ReviewPolicy,
    evaluate_review_readiness,
)
from .lifecycle.decisions import evaluate_run_staleness
from .persistence import append_event
from .verification_plans import assess

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.models import Task
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = ["RecoveryResult", "recovery_sweep"]

logger = logging.getLogger(__name__)
_PAGE_SIZE = 128
# Scheduled Runs are recovered with their delivery reservation under the
# scheduler's project lock. A workspace sweep cannot claim that authority.
_CANDIDATES = """
WITH candidates(id) AS (
    SELECT rowid FROM runtime_jobs
    WHERE rowid > ?1 AND kind != 'scheduled_job' AND status IN
        ('pending','queued','starting','running','cancelling','cancel_requested')
    UNION
    SELECT r.rowid FROM tasks t
    JOIN state_transitions s ON s.task_id=t.id
        AND s.id=(SELECT MAX(id) FROM state_transitions WHERE task_id=t.id)
    JOIN runtime_jobs r ON r.task_id=t.id
        AND r.claim_started_at=s.timestamp AND r.claim_id IS s.user_id
    WHERE t.status='running' AND s.to_state='running'
        AND r.rowid > ?1 AND r.status!='waiting_input'
)
SELECT r.rowid AS cursor, r.* FROM candidates c
JOIN runtime_jobs r ON r.rowid=c.id ORDER BY c.id LIMIT ?2
"""


@dataclass
class RecoveryResult:
    """Counts of newly recorded outcomes, safe to aggregate without user data."""

    settled: int = 0
    repaired: int = 0
    deferred: int = 0
    unreadable: int = 0


def _defer(
    db: sqlite3.Connection, run: RuntimeJobRecord, now: datetime, reason: str
) -> None:
    """Record an ambiguous case only once, even across concurrent sweepers."""
    existing = db.execute(
        "SELECT 1 FROM run_events WHERE run_id=? AND type='recovery.skipped' "
        "AND reason=? LIMIT 1",
        (run.job_id, reason),
    ).fetchone()
    if not existing:
        append_event(
            db, run.job_id, "recovery.skipped", run.status, now.isoformat(), reason
        )


def _ready(
    db: sqlite3.Connection, storage: ProjectStorage, run: RuntimeJobRecord, task: Task
) -> bool:
    acceptance = assess(db, storage, run.job_id, task.id)
    if action_hold(db, f"task:{task.id}") or (
        acceptance.required and acceptance.status != "verified"
    ):
        return False
    records = list_evidence(db, run.job_id)
    if (
        not records
        or any(
            row.task_id != task.id or row.producer_task_id != task.id for row in records
        )
        or not any(
            row.evidence_type == "run" and row.payload.get("run_id") == run.job_id
            for row in records
        )
    ):
        return False
    facts = [Evidence(row.evidence_type, row.status, row.payload) for row in records]
    policy = ReviewPolicy.for_task(
        task,
        changed=any(
            item.evidence_type == "change" and item.status != "not_applicable"
            for item in facts
        ),
    )
    return evaluate_review_readiness(policy, facts).ready


def _reconcile_task(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    run: RuntimeJobRecord,
    now: datetime,
) -> bool:
    """Check the current task generation and its evidence in the writer transaction."""
    from penguin.project.models import TaskPhase, TaskStatus

    if not run.task_id or not run.claim_started_at or not run.terminal:
        return False
    row = db.execute(
        "SELECT * FROM tasks WHERE status='running' AND id=?", (run.task_id,)
    ).fetchone()
    if not row:
        return False
    if db.execute(
        "SELECT 1 FROM verification_submissions WHERE run_id=?", (run.job_id,)
    ).fetchone():
        return False
    current = claim_attempt(db, storage, run.task_id)
    if not current or current.job_id != run.job_id:
        _defer(db, run, now, "newer_claim")
        return False
    task = storage._row_to_task(row)
    if any(
        isinstance(item, dict) and item.get("status") == "open"
        for item in task.metadata.get("clarification_requests") or []
    ):
        _defer(db, run, now, "clarification_open")
        return False
    if db.execute(
        "SELECT 1 FROM runtime_jobs WHERE task_id=? AND job_id!=? AND status IN "
        "('pending','queued','starting','running','cancelling',"
        "'cancel_requested','waiting_input') "
        "LIMIT 1",
        (run.task_id, run.job_id),
    ).fetchone():
        _defer(db, run, now, "another_attempt_active")
        return False
    if run.status in {"completed", "succeeded", "pending_review"}:
        if _ready(db, storage, run, task):
            target, reason = TaskStatus.PENDING_REVIEW, "evidence_verified"
        else:
            target, reason = TaskStatus.FAILED, "missing_review_evidence"
    elif run.status == "cancelled":
        target, reason = TaskStatus.CANCELLED, "attempt_cancelled"
    else:
        target, reason = TaskStatus.FAILED, "interrupted_attempt"

    if target == TaskStatus.PENDING_REVIEW:
        task.mark_pending_review("Recovered from verified Run evidence")
    elif not task.transition_to(target, reason, "recovery"):
        _defer(db, run, now, "invalid_transition")
        return False
    transition = task.transition_history[-1]
    stamp = now.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
    transition.user_id = "recovery"
    transition.timestamp = stamp
    transition.reason = reason
    if task.phase == TaskPhase.DONE and target != TaskStatus.PENDING_REVIEW:
        raise ValueError("Invalid project task phase")
    changed = db.execute(
        """UPDATE tasks SET status=?, phase=?, phase_started_at=?, updated_at=?,
               review_notes=? WHERE id=? AND status='running' AND updated_at=?""",
        (
            target.value,
            task.phase.value,
            task.phase_started_at,
            stamp,
            task.review_notes,
            task.id,
            row["updated_at"],
        ),
    )
    if changed.rowcount != 1:
        return False
    storage._insert_state_transition(db, task.id, transition)
    if target == TaskStatus.PENDING_REVIEW:
        db.execute(
            """INSERT OR IGNORE INTO run_reviews(run_id,task_id,decision,report_id)
               VALUES(?,?,'pending',(SELECT report_id FROM verification_reports
               WHERE run_id=? ORDER BY rowid DESC LIMIT 1))""",
            (run.job_id, task.id, run.job_id),
        )
    append_event(
        db, run.job_id, f"task.{target.value}", run.status, now.isoformat(), reason
    )
    return True


def _recover(
    storage: ProjectStorage, run_id: str, policy: LifecyclePolicy, now: datetime
) -> tuple[bool, bool, bool]:
    """Re-read after taking the lock. Never act on a stale sweep snapshot."""
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
        ).fetchone()
        if not row:
            return False, False, False
        run = storage._row_to_runtime_job(row)
        decision = evaluate_run_staleness(run, policy, now, owner_exited=True)
        if not (decision or run.terminal):
            return False, False, False
        if not owner_has_exited(run.process_owner):
            _defer(db, run, now, "owner_unconfirmed")
            db.commit()
            return False, False, True
        settled = False
        if decision is not None:
            settled = settle_attempt(
                db, run, decision.status, decision.reason, timestamp=now.isoformat()
            )
            run = storage._row_to_runtime_job(
                db.execute(
                    "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
                ).fetchone()
            )
        repaired = _reconcile_task(db, storage, run, now)
        db.commit()
        return settled, repaired, False


def recovery_sweep(
    storage: ProjectStorage,
    *,
    policy: LifecyclePolicy = LifecyclePolicy(),
    now: datetime | None = None,
) -> RecoveryResult:
    """Settle only confirmed local exits, then reconcile exact orphaned claims."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    result = RecoveryResult()
    cursor = 0
    while True:
        with storage._get_connection() as db:
            rows = db.execute(_CANDIDATES, (cursor, _PAGE_SIZE)).fetchall()
        for row in rows:
            cursor = row["cursor"]
            try:
                run = storage._row_to_runtime_job(row)
                if not run.terminal and not evaluate_run_staleness(
                    run, policy, now, owner_exited=True
                ):
                    continue
                settled, repaired, deferred = _recover(storage, run.job_id, policy, now)
                result.settled += int(settled)
                result.repaired += int(repaired)
                result.deferred += int(deferred)
            except (TypeError, ValueError, KeyError):
                result.unreadable += 1
                logger.warning("Skipping a malformed local Run record")
        if len(rows) < _PAGE_SIZE:
            return result
