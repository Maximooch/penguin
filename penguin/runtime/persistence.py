"""Transactional writes shared by project claims, legacy jobs and recovery."""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING

from .actions import close_actions, ensure_action_schema
from .runs import public_status

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.runtime_jobs import RuntimeJobRecord

__all__ = ["append_event", "ensure_run_schema", "write_job"]

_COLUMNS = {
    "parent_run_id": "TEXT",
    "attempt_number": "INTEGER NOT NULL DEFAULT 1 CHECK(attempt_number > 0)",
    "agent_id": "TEXT",
    "environment_id": "TEXT",
    "heartbeat_at": "TEXT",
    "idempotency_key": "TEXT",
    "status_reason": "TEXT",
    "cancel_requested_at": "TEXT",
    "timeout_seconds": "INTEGER",
    "process_owner": "TEXT",
    "claim_id": "TEXT",
    "claim_started_at": "TEXT",
    "action_owner": "TEXT",
    "action_generation": "INTEGER NOT NULL DEFAULT 0",
}


def ensure_run_schema(db: sqlite3.Connection) -> None:
    """Upgrade existing projects in place under the project's writer lock."""
    from .action_files import ensure_file_schema
    from .connectors import ensure_connector_schema
    from .verification_plans import ensure_verification_schema

    existing = {row["name"] for row in db.execute("PRAGMA table_info(runtime_jobs)")}
    for column, definition in _COLUMNS.items():
        if column not in existing:
            db.execute(f"ALTER TABLE runtime_jobs ADD COLUMN {column} {definition}")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_idempotency "
        "ON runtime_jobs(idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_runtime_claim "
        "ON runtime_jobs(task_id, claim_id, claim_started_at)"
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS run_events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            run_id TEXT NOT NULL,
            type TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT,
            timestamp TEXT NOT NULL
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_run_events_cursor "
        "ON run_events(run_id, sequence)"
    )
    ensure_action_schema(db)
    ensure_file_schema(db)
    ensure_connector_schema(db)
    ensure_verification_schema(db)


def append_event(
    db: sqlite3.Connection,
    run_id: str,
    event_type: str,
    status: str,
    timestamp: str,
    reason: str | None = None,
) -> None:
    """Append in the same transaction as the decision, with no free-text payload."""
    db.execute(
        "INSERT INTO run_events(event_id,run_id,type,status,timestamp,reason) "
        "VALUES (?,?,?,?,?,?)",
        (f"evt_{uuid.uuid4().hex}", run_id, event_type, status, timestamp, reason),
    )


def write_job(
    db: sqlite3.Connection, record: RuntimeJobRecord, *, imported: bool = False
) -> bool:
    """Insert or advance an attempt. Callers must hold the SQLite writer lock.

    The initial write fixes the task, generation, process and idempotency identity.
    In-flight progress must not resurrect a terminal attempt or drop a pending
    cancellation. The executor may report the actual outcome after a request.
    An imported observation records no synthetic execution transitions.
    """
    from penguin.project.runtime_jobs import TERMINAL_RUNTIME_JOB_STATUSES

    current = db.execute(
        "SELECT status,cancel_requested FROM runtime_jobs WHERE job_id=?",
        (record.job_id,),
    ).fetchone()
    if current is not None:
        if imported:
            raise ValueError("Cannot import over an existing Run")
        if current["status"] in TERMINAL_RUNTIME_JOB_STATUSES:
            return False
        if current["cancel_requested"] and not (
            record.terminal or record.cancel_requested
        ):
            return False
        if record.terminal or record.status == "waiting_input":
            close_actions(db, record.job_id, record.status, record.updated_at)
    params = vars(record).copy()
    params.update(
        metadata_json=json.dumps(record.metadata, default=str)
        if record.metadata
        else None,
        process_owner=json.dumps(record.process_owner)
        if record.process_owner
        else None,
        cancel_requested_at=(
            record.cancel_requested_at
            or (record.updated_at if record.cancel_requested else None)
        ),
    )
    db.execute(
        """INSERT INTO runtime_jobs (
            job_id, kind, status, project_id, task_id, session_id, started_at,
            updated_at, finished_at, cancel_requested, cancel_reason,
            result_summary, result_json, error, metadata_json,
            parent_run_id, attempt_number, agent_id, environment_id, heartbeat_at,
            idempotency_key, status_reason, cancel_requested_at, timeout_seconds,
            process_owner, claim_id, claim_started_at
        ) VALUES (
            :job_id, :kind, :status, :project_id, :task_id, :session_id, :started_at,
            :updated_at, :finished_at, :cancel_requested, :cancel_reason,
            :result_summary, :result_json, :error, :metadata_json,
            :parent_run_id, :attempt_number, :agent_id, :environment_id, :heartbeat_at,
            :idempotency_key, :status_reason, :cancel_requested_at, :timeout_seconds,
            :process_owner, :claim_id, :claim_started_at
        ) ON CONFLICT(job_id) DO UPDATE SET
            status=excluded.status,
            updated_at=excluded.updated_at,
            finished_at=excluded.finished_at,
            heartbeat_at=COALESCE(excluded.heartbeat_at, runtime_jobs.heartbeat_at),
            status_reason=excluded.status_reason,
            cancel_requested=runtime_jobs.cancel_requested OR excluded.cancel_requested,
            cancel_requested_at=COALESCE(
                runtime_jobs.cancel_requested_at, excluded.cancel_requested_at
            ),
            cancel_reason=COALESCE(runtime_jobs.cancel_reason, excluded.cancel_reason),
            result_summary=excluded.result_summary,
            result_json=excluded.result_json,
            error=excluded.error,
            metadata_json=excluded.metadata_json""",
        params,
    )
    if current is None or current["status"] != record.status:
        append_event(
            db,
            record.job_id,
            "run.imported" if imported else f"run.{public_status(record.status)}",
            record.status,
            record.updated_at,
            record.status_reason,
        )
    if record.kind == "automation" and (
        record.terminal or record.status == "waiting_input"
    ):
        from .automations import close_automation

        close_automation(db, record)
    return True
