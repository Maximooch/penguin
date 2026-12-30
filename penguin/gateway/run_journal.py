"""Bridge a scheduler reservation to the workspace Run journal in one transaction."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from penguin.project.runtime_jobs import build_runtime_job_record
from penguin.runtime.attempts import settle_attempt
from penguin.runtime.persistence import append_event, write_job
from penguin.system.process_owner import local_process_owner

if TYPE_CHECKING:
    import sqlite3

    from penguin.gateway.jobs import Claim
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = [
    "begin_delivery",
    "close_occurrence",
    "import_history",
    "record_claim",
    "utc_time",
]

_KIND = "scheduled_job"


def utc_time(seconds: float) -> datetime:
    """Use the scheduler's UTC clock for the Run and every transition."""
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _code(value: str | None) -> str | None:
    """Keep only bounded reason codes, never exception text or provider output."""
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", value):
        return value
    return "UNKNOWN_ERROR"


def import_history(db: sqlite3.Connection) -> None:
    """Upgrade Phase 1 in place, preserving IDs, due times and unfinished leases.

    The original status combined execution and delivery. Import one observation
    per row without inventing a start event, process owner or review evidence.
    Only the scheduler that holds the project lock may recover a pending row.
    """
    columns = {row["name"] for row in db.execute("PRAGMA table_info(gateway_runs)")}
    if "status" not in columns:
        return
    db.execute("ALTER TABLE gateway_runs RENAME COLUMN status TO delivery_status")
    db.execute("ALTER TABLE gateway_runs RENAME COLUMN error TO delivery_error")
    rows = db.execute("SELECT * FROM gateway_runs ORDER BY started, rowid").fetchall()
    for row in rows:
        original = row["delivery_status"]
        finished = row["finished"]
        reason = "legacy_schedule"
        error = None
        if finished is None:
            status, delivery = "running", "unknown"
        elif original in {"completed", "delivery_failed"}:
            status = "completed"
            delivery = "delivered" if original == "completed" else "failed"
            error = _code(row["delivery_error"])
        elif original == "failed":
            status, delivery = "failed", "not_attempted"
            reason = _code(row["delivery_error"]) or reason
        else:
            status = (
                original if original in {"timed_out", "cancelled"} else "interrupted"
            )
            delivery = "unknown"
        start = utc_time(row["started"]).isoformat()
        end = utc_time(finished).isoformat() if finished is not None else None
        run = build_runtime_job_record(
            job_id=row["run_id"],
            kind=_KIND,
            session_id=row["session_id"],
            status=status,
            status_reason=reason,
            started_at=start,
            updated_at=end or start,
            finished_at=end,
        )
        write_job(db, run, imported=True)
        db.execute(
            "UPDATE gateway_runs SET delivery_status=?, delivery_error=? "
            "WHERE run_id=?",
            (delivery, error, run.job_id),
        )


def record_claim(db: sqlite3.Connection, claim: Claim, scope: str) -> None:
    """Publish one attempt for this occurrence under the cadence writer lock."""
    stamp = utc_time(claim.started).isoformat()
    run = build_runtime_job_record(
        job_id=claim.run_id,
        kind=_KIND,
        agent_id=claim.job.agent_id,
        session_id=claim.session_id,
        status="running",
        started_at=stamp,
        updated_at=stamp,
        heartbeat_at=stamp,
        timeout_seconds=claim.job.timeout_seconds,
        idempotency_key=f"schedule:{scope}:{claim.job.id}:{claim.run_id}",
        process_owner=local_process_owner(),
    )
    if db.execute(
        "SELECT 1 FROM runtime_jobs WHERE job_id=?", (claim.run_id,)
    ).fetchone():
        raise ValueError("Scheduled occurrence conflicts with an existing Run")
    write_job(db, run)


def _load(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    scope: str,
    job_id: str,
    run_id: str,
) -> tuple[RuntimeJobRecord, str] | None:
    """Fence late workers by project, job, occurrence and open delivery lease."""
    row = db.execute(
        """SELECT r.*, g.delivery_status FROM gateway_runs g
           JOIN runtime_jobs r ON r.job_id=g.run_id AND r.session_id IS g.session_id
           WHERE g.scope=? AND g.job_id=? AND g.run_id=? AND g.finished IS NULL
             AND r.kind=?""",
        (scope, job_id, run_id, _KIND),
    ).fetchone()
    if row is None:
        return None
    return storage._row_to_runtime_job(row), row["delivery_status"]


def begin_delivery(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    scope: str,
    claim: Claim,
    now: float,
    *,
    review_required: bool,
) -> bool:
    """Commit execution before any externally visible delivery, at most once."""
    current = _load(db, storage, scope, claim.job.id, claim.run_id)
    if current is None:
        return False
    run, delivery = current
    if run.terminal or run.cancel_requested or delivery != "not_attempted":
        return False
    stamp = utc_time(now).isoformat()
    status = "pending_review" if review_required else "completed"
    reason = "review_requested" if review_required else "execution_succeeded"
    if not settle_attempt(db, run, status, reason, timestamp=stamp):
        return False
    db.execute(
        "UPDATE gateway_runs SET delivery_status='pending' WHERE run_id=?",
        (claim.run_id,),
    )
    append_event(db, claim.run_id, "delivery.pending", status, stamp)
    return True


def close_occurrence(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    scope: str,
    job_id: str,
    run_id: str,
    now: float,
    outcome: str,
    error: str | None,
) -> str | None:
    """Release the reservation without overwriting a settled execution.

    An interruption during delivery leaves its external effect unknown. A stale
    worker cannot acknowledge, re-run or re-deliver after the lease closes.
    """
    current = _load(db, storage, scope, job_id, run_id)
    if current is None:
        return None
    run, delivery = current
    stamp = utc_time(now).isoformat()
    error = _code(error)
    delivery_error = None
    if delivery == "pending":
        if outcome == "completed":
            delivery = "delivered"
        elif outcome == "delivery_failed":
            delivery, delivery_error = "failed", error or "DELIVERY_FAILED"
        elif outcome == "delivery_unknown":
            delivery, delivery_error = "unknown", "DELIVERY_UNKNOWN"
        else:
            delivery, delivery_error = "unknown", f"DELIVERY_{outcome.upper()}"
            outcome = "delivery_unknown"
        append_event(
            db, run_id, f"delivery.{delivery}", run.status, stamp, delivery_error
        )
    elif not run.terminal:
        if run.cancel_requested:
            outcome = "cancelled"
            error = "cancel_requested"
        reasons = {
            "interrupted": "scheduler_interrupted",
            "cancelled": "executor_stopped",
            "timed_out": "execution_deadline",
            "completed": "execution_succeeded",
            "failed": "execution_failed",
        }
        if outcome not in reasons:
            raise ValueError("Invalid scheduled execution outcome")
        settle_attempt(db, run, outcome, error or reasons[outcome], timestamp=stamp)
    else:
        # A workspace recovery sweep may have settled the Run first.
        outcome = run.status
    db.execute(
        """UPDATE gateway_runs SET finished=?, delivery_status=?, delivery_error=?
           WHERE run_id=?""",
        (now, delivery, delivery_error, run_id),
    )
    return outcome
