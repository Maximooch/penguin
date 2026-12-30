"""Durable admission of authenticated GitHub events without storing their bodies."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from penguin.config import get_user_config_path
from penguin.system.process_owner import local_process_owner, owner_has_exited
from penguin.web.services.github_replay import reserve_delivery
from penguin.web.services.web_admission import private_database
from penguin.web.services.web_redis import configured_redis

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = ["AdmissionFull", "Delivery", "DeliveryQueue", "Work", "digest"]

_TERMINAL = frozenset({"complete", "denied", "failed", "interrupted", "unknown"})


def digest(value: str) -> str:
    """Hash untrusted identifiers and command text before storing receipts."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class AdmissionFull(RuntimeError):
    """The configured worker has reached its admission bound."""


@dataclass(frozen=True)
class Delivery:
    """Only provider-supplied object identities and content hashes are durable."""

    repository: str
    repo_id: int
    installation: int
    number: int
    actor_id: int
    actor: str
    command: str
    comment_id: int = 0
    body_hash: str = ""
    head: str = ""

    @property
    def key(self) -> str:
        """Treat a redelivery under another HTTP delivery ID as the same action."""
        resource = (
            f"comment/{self.comment_id}"
            if self.comment_id
            else f"head/{self.number}/{self.head}"
        )
        return digest(f"{self.repo_id}/{resource}")

    @property
    def session(self) -> str:
        """Isolate each repository, installation and issue conversation."""
        identity = digest(f"{self.installation}/{self.repo_id}/{self.number}")
        return "github-" + identity[:32]


@dataclass(frozen=True)
class Work:
    """A unique fenced claim for one running job."""

    delivery: Delivery
    claim_id: str


class DeliveryQueue:
    """Serialize admission and claim transitions across processes on this host."""

    def __init__(self, path: Path | None = None, *, capacity: int = 256) -> None:
        self.path = path or get_user_config_path().parent / "github" / "deliveries.db"
        self.capacity = capacity
        self._redis = configured_redis()
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                delivery_id TEXT PRIMARY KEY, operation TEXT UNIQUE,
                accepted REAL NOT NULL, job TEXT, state TEXT NOT NULL,
                claim_id TEXT, owner TEXT, reply_hash TEXT, comment INTEGER
            )""")
            db.execute("""CREATE INDEX IF NOT EXISTS pending_dispatch
                          ON deliveries (state, accepted)""")
            if self._redis is not None:
                # Commit a private queue identity before the first reservation.
                # A restarted owner can retry an ambiguous Redis write safely.
                db.execute("""CREATE TABLE IF NOT EXISTS replay_identity (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    queue TEXT NOT NULL
                )""")
                db.execute(
                    "INSERT OR IGNORE INTO replay_identity VALUES(1, ?)",
                    (uuid.uuid4().hex,),
                )
                identity = db.execute(
                    "SELECT queue FROM replay_identity WHERE singleton=1"
                ).fetchone()[0]
                location = os.path.normcase(self.path.resolve())
                self._queue = digest(f"{identity}/{socket.gethostname()}/{location}")

    def close(self) -> None:
        """Release optional shared replay resources owned by this queue."""
        if self._redis is not None:
            self._redis.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(
            private_database(self.path), timeout=2, isolation_level=None
        )
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def admit(
        self, delivery_id: str, job: Delivery | None, *, now: float | None = None
    ) -> bool:
        """Commit before HTTP acknowledgement. Only non-actionable receipts expire."""
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,160}", delivery_id):
            raise ValueError("Invalid delivery ID")
        now = time.time() if now is None else now
        try:
            seconds = float(
                os.getenv("PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS", "600")
            )
        except ValueError:
            seconds = 600
        if not math.isfinite(seconds) or seconds < 1:
            seconds = 600
        seconds = min(seconds, 86400)
        key = job.key if job else None
        identifier = digest(delivery_id)
        with self._write() as db:
            db.execute(
                "DELETE FROM deliveries WHERE state='ignored' AND accepted<=?",
                (now - seconds,),
            )
            if db.execute(
                "SELECT 1 FROM deliveries WHERE delivery_id=? OR operation=?",
                (identifier, key),
            ).fetchone():
                return False
            if (
                job
                and db.execute(
                    "SELECT count(*) FROM deliveries "
                    "WHERE state IN ('queued','running','publishing')"
                ).fetchone()[0]
                >= self.capacity
            ):
                raise AdmissionFull
            serialized = json.dumps(asdict(job), sort_keys=True) if job else None
            db.execute(
                """INSERT INTO deliveries(delivery_id, operation, accepted, job, state)
                   VALUES (?,?,?,?,?)""",
                (
                    identifier,
                    key,
                    now,
                    serialized,
                    "queued" if job else "ignored",
                ),
            )
            # This row is invisible to the worker until the transaction commits.
            # An unavailable shared store rolls back local admission. Never undo
            # an ambiguous external reservation on behalf of another host.
            if self._redis is not None and not reserve_delivery(
                self._redis,
                queue=self._queue,
                delivery=identifier,
                operation=key,
                job=serialized,
                ttl=math.ceil(seconds),
            ):
                db.execute("DELETE FROM deliveries WHERE delivery_id=?", (identifier,))
                return False
        return True

    def claim(self) -> Work | None:
        """Claim one pending operation without running provider I/O under a lock."""
        with self._write() as db:
            row = db.execute(
                """SELECT operation, job FROM deliveries WHERE state='queued'
                   ORDER BY accepted, rowid LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            work = Work(Delivery(**json.loads(row["job"])), uuid.uuid4().hex)
            if row["operation"] != work.delivery.key:
                raise ValueError("Inconsistent delivery identity")
            db.execute(
                """UPDATE deliveries SET state='running',claim_id=?,owner=?
                   WHERE operation=? AND state='queued'""",
                (work.claim_id, json.dumps(local_process_owner()), work.delivery.key),
            )
            return work

    def publishing(self, work: Work, body: str) -> None:
        """Record the output digest before attempting the external comment."""
        with self._write() as db:
            changed = db.execute(
                """UPDATE deliveries SET state='publishing',reply_hash=?
                   WHERE operation=? AND claim_id=? AND state='running'""",
                (digest(body), work.delivery.key, work.claim_id),
            ).rowcount
            if changed != 1:
                raise ValueError("Lost GitHub delivery ownership")

    def finish(self, work: Work, state: str, comment: int | None = None) -> bool:
        """Settle one owned claim without overwriting another worker's outcome."""
        if state not in _TERMINAL or (
            state == "complete"
            and (type(comment) is not int or not 0 < comment < 2**63)
        ):
            raise ValueError("Invalid delivery result")
        if state != "complete":
            comment = None
        with self._write() as db:
            row = db.execute(
                "SELECT state FROM deliveries WHERE operation=? AND claim_id=?",
                (work.delivery.key, work.claim_id),
            ).fetchone()
            if not row or row["state"] not in {"running", "publishing"}:
                return False
            if row["state"] == "publishing" and state != "complete":
                state = "unknown"
            if state == "complete" and row["state"] != "publishing":
                raise ValueError("Missing publication intent")
            db.execute(
                """UPDATE deliveries SET state=?, comment=?, owner=NULL, claim_id=NULL
                   WHERE operation=?""",
                (state, comment, work.delivery.key),
            )
            return True

    def recover(self) -> int:
        """Never re-run interrupted inference or blindly repeat a comment."""
        changed = 0
        with self._write() as db:
            rows = db.execute(
                """SELECT operation,state,owner FROM deliveries
                   WHERE state IN ('running','publishing')"""
            ).fetchall()
            for row in rows:
                if not owner_has_exited(json.loads(row["owner"])):
                    continue
                state = "unknown" if row["state"] == "publishing" else "interrupted"
                db.execute(
                    """UPDATE deliveries SET state=?, owner=NULL, claim_id=NULL
                       WHERE operation=?""",
                    (state, row["operation"]),
                )
                changed += 1
        return changed

    def state(self, delivery: Delivery) -> str | None:
        """Read a job's terminal or active status for operator inspection."""
        with self._write() as db:
            row = db.execute(
                "SELECT state FROM deliveries WHERE operation=?", (delivery.key,)
            ).fetchone()
        return row["state"] if row else None

    def unresolved(self) -> list[tuple[Delivery, str]]:
        """Return a bounded set of unconfirmed writes for read-only reconciliation."""
        with self._write() as db:
            rows = db.execute(
                """SELECT job, reply_hash FROM deliveries
                   WHERE state='unknown' AND reply_hash IS NOT NULL
                   ORDER BY accepted DESC LIMIT 32"""
            ).fetchall()
        return [(Delivery(**json.loads(row["job"])), row["reply_hash"]) for row in rows]

    def confirm(self, job: Delivery, reply_hash: str, comment: int) -> bool:
        """Accept only a matching result for an unresolved publication."""
        if type(comment) is not int or not 0 < comment < 2**63:
            raise ValueError("Invalid comment receipt")
        with self._write() as db:
            return (
                db.execute(
                    """UPDATE deliveries SET state='complete',comment=?
                   WHERE operation=? AND reply_hash=? AND state='unknown'""",
                    (comment, job.key, reply_hash),
                ).rowcount
                == 1
            )
