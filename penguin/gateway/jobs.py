"""UTC schedules and durable, transactional claims in ProjectManager's SQLite DB."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from penguin.gateway import outbox, run_journal
from penguin.gateway.channels import (
    AgentId,
    DeliveryConfig,
    GatewayError,
    ScheduledResult,
    Text,
    session_prefix,
)
from penguin.project.storage import ProjectStorage
from penguin.runtime.runs import Run, Runs, public_status
from penguin.system.atomic_storage import atomic_write_text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from penguin.gateway.channels import OutboundMessage

__all__ = ["Claim", "JobStore", "ScheduledJob"]

logger = logging.getLogger(__name__)
_KEEP_RUNS = 100


class ScheduledJob(BaseModel):
    """A five-field UTC cron expression or an anchored interval heartbeat."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    id: AgentId
    prompt: Text
    agent_id: AgentId = "default"
    cron_expression: str | None = Field(default=None, max_length=256)
    interval_seconds: int | None = Field(default=None, ge=1, le=366 * 86400)
    offset_seconds: int = Field(default=0, ge=0, le=86400)
    timeout_seconds: int = Field(default=600, ge=1, le=86400)
    delivery: DeliveryConfig = Field(default_factory=DeliveryConfig)

    @model_validator(mode="after")
    def check_schedule(self) -> ScheduledJob:
        """Reject ambiguous, invalid or unbounded schedules before persistence."""
        if (self.cron_expression is None) == (self.interval_seconds is None):
            raise ValueError(
                "Specify exactly one of cron_expression or interval_seconds"
            )
        if self.interval_seconds:
            if self.offset_seconds >= self.interval_seconds:
                raise ValueError("offset_seconds must be shorter than the interval")
        else:
            expression = self.cron_expression or ""
            if (
                len(expression.split()) != 5
                or re.search(r"\b[Rr]\b", expression)
                or not croniter.is_valid(expression)
            ):
                raise ValueError("Expected a five-field UTC cron expression")
            # Use a UTC base after the epoch even with a stagger on Windows.
            self.next_after(86400)
        return self

    def next_after(self, now: float, due: float | None = None) -> float:
        """Advance past missed ticks without drifting from the original cadence."""
        if self.interval_seconds:
            if due is None:
                return now + self.interval_seconds + self.offset_seconds
            intervals = int((now - due) // self.interval_seconds) + 1
            return due + max(1, intervals) * self.interval_seconds
        start = datetime.fromtimestamp(now - self.offset_seconds, tz=timezone.utc)
        schedule = croniter(self.cron_expression, start, max_years_between_matches=8)
        return schedule.get_next(float) + self.offset_seconds


@dataclass(frozen=True)
class Claim:
    """One already-advanced occurrence. Never replay it after a crash."""

    job: ScheduledJob
    run_id: str
    session_id: str
    started: float


class JobStore:
    """Short-lived SQLite connections, scoped to the operator's project root."""

    def __init__(self, database: Path | ProjectStorage, project: Path) -> None:
        self.storage = (
            database
            if isinstance(database, ProjectStorage)
            else ProjectStorage(database)
        )
        self.database = self.storage.db_path
        self.project = project.resolve()
        self.scope = hashlib.sha256(str(self.project).encode()).hexdigest()[:24]
        self.logs = self.database.parent / "server-logs" / "jobs" / self.scope
        with self._connection() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS gateway_jobs (
                    scope TEXT NOT NULL, id TEXT NOT NULL, definition TEXT NOT NULL,
                    due REAL NOT NULL, PRIMARY KEY(scope, id)
                );
                CREATE INDEX IF NOT EXISTS gateway_jobs_due ON gateway_jobs(scope, due);
                CREATE TABLE IF NOT EXISTS gateway_runs (
                    run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, job_id TEXT NOT NULL,
                    due REAL NOT NULL, started REAL NOT NULL, finished REAL,
                    session_id TEXT, delivery_status TEXT NOT NULL, delivery_error TEXT
                );
                CREATE INDEX IF NOT EXISTS gateway_runs_lookup
                    ON gateway_runs(scope, job_id, started DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS gateway_running
                    ON gateway_runs(scope, job_id) WHERE finished IS NULL;
            """)
            run_journal.import_history(db)
            outbox.ensure_outbox(db)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """Commit on success and always release SQLite locks and file handles."""
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, job: ScheduledJob, now: float) -> str:
        """Create a schedule. Duplicate IDs do not replace executable prompts."""
        try:
            with self._connection() as db:
                db.execute(
                    "INSERT INTO gateway_jobs VALUES (?, ?, ?, ?)",
                    (self.scope, job.id, job.model_dump_json(), job.next_after(now)),
                )
        except sqlite3.IntegrityError as exc:
            raise GatewayError(
                "A job with this ID already exists", code="DUPLICATE_JOB"
            ) from exc
        return job.id

    def remove(self, job_id: str) -> None:
        """Remove future occurrences, retaining recent run history."""
        with self._connection() as db:
            removed = db.execute(
                "DELETE FROM gateway_jobs WHERE scope=? AND id=?", (self.scope, job_id)
            )
            if not removed.rowcount:
                raise GatewayError("Unknown job", code="UNKNOWN_JOB")

    def cancel(self, run_id: str) -> Run:
        """Ask the Run owner to stop one occurrence in the current project."""
        with self._connection() as db:
            owned = db.execute(
                """SELECT 1 FROM gateway_runs g JOIN runtime_jobs r
                   ON r.job_id=g.run_id AND r.session_id IS g.session_id
                   WHERE g.scope=? AND g.run_id=? AND r.kind='scheduled_job'""",
                (self.scope, run_id),
            ).fetchone()
        if owned:
            try:
                run = Runs(self.storage).cancel(run_id)
            except ValueError as exc:
                raise GatewayError(
                    "Run cannot accept cancellation", code="NOT_CANCELLABLE"
                ) from exc
            if run is not None:
                return run
        raise GatewayError("Unknown scheduled Run", code="UNKNOWN_RUN")

    def entries(self) -> list[dict[str, Any]]:
        """Return definitions and next run times in deterministic order."""
        with self._connection() as db:
            rows = db.execute(
                """SELECT definition,due,
                    (SELECT COUNT(*) FROM run_actions a
                     WHERE a.work_key='schedule:' || j.scope || ':' || j.id
                       AND a.review_required=1) AS unresolved_actions
                   FROM gateway_jobs j WHERE scope=? ORDER BY due,id""",
                (self.scope,),
            )
            return [
                {
                    **json.loads(row["definition"]),
                    "next_run": row["due"],
                    "unresolved_actions": row["unresolved_actions"],
                }
                for row in rows
            ]

    def recover(self, now: float) -> None:
        """Close orphaned runs only while holding the scheduler ownership lock."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT run_id, job_id FROM gateway_runs "
                "WHERE scope=? AND finished IS NULL",
                (self.scope,),
            ).fetchall()
            for row in rows:
                if outbox.recover_delivery(db, self.scope, row["run_id"]):
                    continue
                outcome = run_journal.close_occurrence(
                    db,
                    self.storage,
                    self.scope,
                    row["job_id"],
                    row["run_id"],
                    now,
                    "interrupted",
                    None,
                )
                if outcome is None:
                    raise ValueError("Open schedule reservation has no matching Run")
                self._prune(db, row["job_id"])
        for row in rows:
            self._export(row["job_id"])

    def claim(self, now: float, limit: int) -> list[Claim]:
        """Reserve due jobs and advance each schedule in one write transaction."""
        claims = []
        with self._connection() as db:
            # Idle polling should not compete with ProjectManager writers.
            if (
                limit <= 0
                or not db.execute(
                    "SELECT 1 FROM gateway_jobs WHERE scope=? AND due<=? LIMIT 1",
                    (self.scope, now),
                ).fetchone()
            ):
                return []
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT definition, due FROM gateway_jobs AS j
                WHERE scope=? AND due<=? AND NOT EXISTS (
                    SELECT 1 FROM gateway_runs AS r
                    WHERE r.scope=j.scope AND r.job_id=j.id AND r.finished IS NULL
                ) AND NOT EXISTS (
                    SELECT 1 FROM run_actions AS a
                    WHERE a.work_key='schedule:' || j.scope || ':' || j.id
                      AND a.review_required=1
                ) ORDER BY due,id LIMIT ?""",
                (self.scope, now, limit),
            ).fetchall()
            for row in rows:
                job = ScheduledJob.model_validate_json(row["definition"])
                run_id = uuid4().hex
                session = session_prefix(self.project, "job", job.agent_id) + run_id
                claim = Claim(job, run_id, session, now)
                db.execute(
                    "UPDATE gateway_jobs SET due=? WHERE scope=? AND id=?",
                    (job.next_after(now, row["due"]), self.scope, job.id),
                )
                db.execute(
                    """INSERT INTO gateway_runs
                       (run_id, scope, job_id, due, started, session_id,
                        delivery_status)
                       VALUES (?, ?, ?, ?, ?, ?, 'not_attempted')""",
                    (claim.run_id, self.scope, job.id, row["due"], now, session),
                )
                run_journal.record_claim(db, claim, self.scope)
                claims.append(claim)
        return claims

    def begin_delivery(self, claim: Claim, now: float, review_required: bool) -> bool:
        """Return permission to send only after committing the execution outcome."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            return run_journal.begin_delivery(
                db,
                self.storage,
                self.scope,
                claim,
                now,
                review_required=review_required,
            )

    def queue_result(
        self, claim: Claim, now: float, result: OutboundMessage
    ) -> outbox.DeliveryTicket | None:
        """Atomically settle the Run and preserve its unsent private envelope."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not run_journal.begin_delivery(
                db,
                self.storage,
                self.scope,
                claim,
                now,
                review_required=isinstance(result, ScheduledResult)
                and result.review_required,
            ):
                return None
            return outbox.enqueue(db, self.scope, claim, result)

    def claim_deliveries(self, limit: int) -> list[outbox.DeliveryTicket]:
        """Reclaim unsent notifications without consuming a cadence slot."""
        with self._connection() as db:
            return outbox.claim_queued(db, self.scope, limit)

    def before_send(
        self, ticket: outbox.DeliveryTicket, now: float
    ) -> tuple[ScheduledResult, DeliveryConfig] | None:
        """Return an envelope only once for the current send reservation."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            return outbox.before_send(db, self.scope, ticket, now)

    def finish(
        self,
        claim: Claim | outbox.DeliveryTicket,
        now: float,
        status: str,
        error: str | None,
    ) -> str | None:
        """Record terminal state once and keep a bounded metadata-only history."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if isinstance(claim, outbox.DeliveryTicket):
                if not outbox.finish_send(db, self.scope, claim, status):
                    return None
                job_id = claim.job_id
            else:
                if db.execute(
                    "SELECT 1 FROM gateway_outbox WHERE run_id=?", (claim.run_id,)
                ).fetchone():
                    return None
                job_id = claim.job.id
            outcome = run_journal.close_occurrence(
                db,
                self.storage,
                self.scope,
                job_id,
                claim.run_id,
                now,
                status,
                error,
            )
            if outcome is None:
                if isinstance(claim, outbox.DeliveryTicket):
                    raise ValueError("Delivery has no matching open reservation")
                return None
            self._prune(db, job_id)
        self._export(job_id)
        return outcome

    def _prune(self, db: sqlite3.Connection, job_id: str) -> None:
        """Bound completed and interrupted history in the same transaction."""
        db.execute(
            """DELETE FROM gateway_runs WHERE rowid IN (
                SELECT rowid FROM gateway_runs WHERE scope=? AND job_id=?
                AND finished IS NOT NULL ORDER BY started DESC, rowid DESC
                LIMIT -1 OFFSET ?
            )""",
            (self.scope, job_id, _KEEP_RUNS),
        )

    def history(self, job_id: str) -> list[dict[str, Any]]:
        """Return most recent occurrences first, without prompts or output."""
        with self._connection() as db:
            rows = db.execute(
                """SELECT g.run_id,g.job_id,g.due,g.started,g.finished,
                          r.session_id,r.agent_id,r.status,r.status_reason,
                          g.delivery_status,g.delivery_error,
                          (SELECT COUNT(*) FROM run_actions a
                           WHERE a.run_id=g.run_id AND a.review_required=1)
                              AS unresolved_actions
                   FROM gateway_runs g JOIN runtime_jobs r ON r.job_id=g.run_id
                     AND r.session_id IS g.session_id AND r.kind='scheduled_job'
                   WHERE g.scope=? AND g.job_id=?
                   ORDER BY g.started DESC,g.rowid DESC LIMIT ?""",
                (self.scope, job_id, _KEEP_RUNS),
            )
            return [
                {
                    **dict(row),
                    "status": public_status(row["status"]),
                    "error": row["status_reason"]
                    if row["status"] == "failed"
                    else None,
                }
                for row in rows
            ]

    def _export(self, job_id: str) -> None:
        """Mirror bounded history as JSONL. SQLite remains authoritative."""
        try:
            self.logs.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self.logs / f"job-{job_id}.jsonl"
            if path.resolve().parent != self.logs:
                raise OSError("Unexpected job log path")
            atomic_write_text(
                path,
                "".join(
                    json.dumps(row) + "\n" for row in reversed(self.history(job_id))
                ),
            )
        except OSError:
            logger.warning("Could not export job history", exc_info=True)
