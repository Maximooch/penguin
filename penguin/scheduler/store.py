"""Private scheduler approvals and transactional, at-most-once due slots."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from penguin.daemon.state import indirect
from penguin.system.process_owner import local_process_owner, owner_has_exited

from .models import ScheduledAttempt, ScheduledJob, ScheduleState, validate_id

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from penguin.daemon.state import Layout

__all__ = ["Claim", "SchedulerStore"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, automation_id TEXT NOT NULL UNIQUE,
    spec TEXT NOT NULL, next_due INTEGER NOT NULL, remaining_runs INTEGER NOT NULL,
    pause_reason TEXT, last_ready TEXT
);
CREATE INDEX IF NOT EXISTS schedules_due
ON schedules(next_due) WHERE pause_reason IS NULL;
CREATE TABLE IF NOT EXISTS schedule_attempts (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL, automation_id TEXT NOT NULL,
    due_at INTEGER NOT NULL, claimed_at INTEGER NOT NULL, owner TEXT NOT NULL,
    status TEXT NOT NULL, reason TEXT, run_id TEXT, session_id TEXT,
    finished_at INTEGER, delivery TEXT,
    UNIQUE(automation_id, due_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS schedule_inflight
ON schedule_attempts(job_id) WHERE finished_at IS NULL;
CREATE INDEX IF NOT EXISTS schedule_history
ON schedule_attempts(job_id, claimed_at DESC);
"""


@dataclass(frozen=True)
class Claim:
    """A single reserved due occurrence, still subject to dispatch checks."""

    id: str
    automation_id: str
    job: ScheduledJob
    last_ready: str | None


class SchedulerStore:
    """Keep authority outside the tool-writable project and its automation ledger."""

    def __init__(self, layout: Layout) -> None:
        if layout.directory.resolve().is_relative_to(layout.workspace.resolve()):
            raise ValueError("Scheduler approvals must be outside the workspace")
        self.layout = layout
        self.path = layout.directory / "schedules.sqlite3"

    @contextmanager
    def _connection(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        self.layout.prepare()
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = self.path.with_name(self.path.name + suffix)
            if indirect(path) or (path.exists() and not path.is_file()):
                raise ValueError("Unsafe scheduler database path")
        mode = "rwc" if create else "rw"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)
        db.row_factory = sqlite3.Row
        try:
            if create:
                db.executescript(_SCHEMA)
            with db:
                yield db
        finally:
            db.close()

    def add(
        self,
        job: ScheduledJob,
        automation_id: str,
        now: int,
        *,
        configure: Callable[[], None] | None = None,
    ) -> None:
        """Enroll a new immutable definition. Replacing one requires removal."""
        validate_id(automation_id)
        with self._connection(create=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM schedules WHERE id=? UNION ALL "
                "SELECT 1 FROM schedule_attempts WHERE job_id=? "
                "AND finished_at IS NULL",
                (job.id, job.id),
            ).fetchone():
                raise ValueError("Job already exists or is draining")
            if configure is not None:
                configure()
            db.execute(
                "INSERT INTO schedules(id,automation_id,spec,next_due,remaining_runs) "
                "VALUES(?,?,?,?,?)",
                (
                    job.id,
                    automation_id,
                    json.dumps(asdict(job)),
                    job.next_due(now),
                    job.max_runs,
                ),
            )

    def list_jobs(self) -> list[ScheduleState]:
        """Return schedules without exposing private prompts."""
        if not self.path.exists():
            return []
        with self._connection() as db:
            rows = db.execute("SELECT * FROM schedules ORDER BY id").fetchall()
        return [
            ScheduleState(
                job.id,
                row["automation_id"],
                job.agent_id,
                job.cron_expression,
                job.interval_seconds,
                job.project_id,
                row["next_due"],
                row["remaining_runs"],
                row["pause_reason"],
            )
            for row in rows
            for job in [ScheduledJob(**json.loads(row["spec"]))]
        ]

    def history(self, job_id: str, limit: int = 50) -> list[ScheduledAttempt]:
        """Report the newest attempts, including in-flight and deleted jobs."""
        validate_id(job_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("History limit must be between 1 and 1000")
        if not self.path.exists():
            return []
        with self._connection() as db:
            return [
                ScheduledAttempt(**dict(row))
                for row in db.execute(
                    "SELECT id,job_id,due_at,claimed_at,status,reason,"
                    "run_id,session_id,"
                    "finished_at,delivery FROM schedule_attempts WHERE job_id=? "
                    "ORDER BY rowid DESC LIMIT ?",
                    (job_id, limit),
                )
            ]

    def remove(self, job_id: str) -> bool:
        """Revoke future and queued dispatches, retaining only the audit records."""
        validate_id(job_id)
        if not self.path.exists():
            return False
        with self._connection() as db:
            return (
                db.execute("DELETE FROM schedules WHERE id=?", (job_id,)).rowcount == 1
            )

    def pause(self, job_id: str, paused: bool, now: int) -> None:
        """Resume on the next future slot, without replaying the paused interval."""
        validate_id(job_id)
        if not self.path.exists():
            raise ValueError("Unknown job")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM schedules WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown job")
            if not row["remaining_runs"]:
                raise ValueError("The approved run limit has been spent")
            if paused:
                db.execute(
                    "UPDATE schedules SET pause_reason='paused' WHERE id=?", (job_id,)
                )
                db.execute(
                    "UPDATE schedule_attempts SET status='cancelling' "
                    "WHERE job_id=? AND finished_at IS NULL",
                    (job_id,),
                )
            elif row["pause_reason"]:
                job = ScheduledJob(**json.loads(row["spec"]))
                db.execute(
                    "UPDATE schedules SET pause_reason=NULL,next_due=? WHERE id=?",
                    (max(job.next_due(now), row["next_due"]), job_id),
                )

    def claim(self, now: int) -> Claim | None:
        """Advance the next due time and own one occurrence in the same transaction."""
        if not self.path.exists():
            return None
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM schedules s WHERE pause_reason IS NULL AND next_due<=? "
                "AND remaining_runs>0 AND NOT EXISTS "
                "(SELECT 1 FROM schedule_attempts a "
                "WHERE a.job_id=s.id AND a.finished_at IS NULL) "
                "ORDER BY next_due, id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            job = ScheduledJob(**json.loads(row["spec"]))
            claim = Claim(uuid4().hex, row["automation_id"], job, row["last_ready"])
            db.execute(
                "UPDATE schedules SET next_due=? WHERE id=?",
                (job.next_due(now, row["next_due"]), job.id),
            )
            db.execute(
                "INSERT INTO schedule_attempts(id,job_id,automation_id,"
                "due_at,claimed_at,"
                "owner,status) VALUES(?,?,?,?,?,?,'reserved')",
                (
                    claim.id,
                    job.id,
                    claim.automation_id,
                    row["next_due"],
                    now,
                    json.dumps(local_process_owner()),
                ),
            )
            return claim

    def begin(self, claim: Claim, run_id: str, session_id: str) -> bool:
        """Consume one operator-approved dispatch immediately before model entry."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM schedule_attempts WHERE id=? AND automation_id=? "
                "AND status='reserved'",
                (claim.id, claim.automation_id),
            ).fetchone():
                return False
            if not db.execute(
                "UPDATE schedules SET remaining_runs=remaining_runs-1 "
                "WHERE automation_id=? AND remaining_runs>0 AND pause_reason IS NULL",
                (claim.automation_id,),
            ).rowcount:
                return False
            db.execute(
                "UPDATE schedule_attempts SET run_id=?,session_id=?,"
                "status='running' WHERE id=?",
                (run_id, session_id, claim.id),
            )
            return True

    def active(self, claim: Claim) -> bool:
        """Observe revocation across CLI and daemon processes."""
        with self._connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM schedules s JOIN schedule_attempts a "
                    "USING(automation_id) "
                    "WHERE a.id=? AND a.automation_id=? AND a.finished_at IS NULL "
                    "AND s.pause_reason IS NULL AND a.status IN ('reserved','running')",
                    (claim.id, claim.automation_id),
                ).fetchone()
                is not None
            )

    def finish(
        self,
        claim: Claim,
        now: int,
        status: str,
        *,
        reason: str | None = None,
        run_id: str | None = None,
        delivery: str | None = None,
        ready: str | None = None,
    ) -> bool:
        """Finalize once. Failed deliveries never consume a heartbeat change."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                "UPDATE schedule_attempts SET status=?,reason=?,finished_at=?,"
                "run_id=COALESCE(run_id,?),delivery=? WHERE id=? AND automation_id=? "
                "AND finished_at IS NULL",
                (status, reason, now, run_id, delivery, claim.id, claim.automation_id),
            )
            if not changed.rowcount:
                return False
            if status == "succeeded" or reason == "no_ready_tasks":
                db.execute(
                    "UPDATE schedules SET last_ready=? WHERE automation_id=?",
                    (ready, claim.automation_id),
                )
            db.execute(
                "UPDATE schedules SET pause_reason='run_limit' WHERE automation_id=? "
                "AND remaining_runs=0",
                (claim.automation_id,),
            )
            if status == "skipped":
                # Long-idle heartbeats should not fill an operator's disk.
                db.execute(
                    "DELETE FROM schedule_attempts WHERE rowid IN "
                    "(SELECT rowid FROM schedule_attempts WHERE job_id=? "
                    "AND status='skipped' ORDER BY rowid DESC LIMIT -1 OFFSET 1000)",
                    (claim.job.id,),
                )
            return True

    def recover(self, now: int) -> int:
        """Close abandoned slots without replay, only after confirmed local exit."""
        if not self.path.exists():
            return 0
        with self._connection() as db:
            rows = db.execute(
                "SELECT id,owner FROM schedule_attempts WHERE finished_at IS NULL"
            ).fetchall()
            abandoned = [
                row["id"] for row in rows if owner_has_exited(json.loads(row["owner"]))
            ]
            if not abandoned:
                return 0
            db.execute("BEGIN IMMEDIATE")
            changed = db.executemany(
                "UPDATE schedule_attempts SET status='interrupted',"
                "reason='owner_exited',"
                "finished_at=? WHERE id=? AND finished_at IS NULL",
                [(now, key) for key in abandoned],
            ).rowcount
            db.execute(
                "UPDATE schedules SET pause_reason='run_limit' WHERE remaining_runs=0"
            )
            return changed
