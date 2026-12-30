"""Durable delivery records scoped to a runtime, session and owning turn."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.multi.outcomes import ChildExecutionOutcome

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable

    from penguin.multi.records import AgentRuntimeSpec, AgentTaskRecord
    from penguin.multi.store import AgentStore

__all__ = [
    "AgentInbox",
    "MessageDeliveryRecord",
    "create_inbox_table",
    "expire_runtime_messages",
    "settle_task_messages",
]


@dataclass(frozen=True)
class MessageDeliveryRecord:
    """A public receipt. The body and deduplication hash remain in storage."""

    message_id: str
    delivery_id: str
    sender: str
    recipient: str
    session_id: str
    kind: str
    mode: str
    state: str
    source_task_id: str | None
    target_task_id: str | None
    accepted_at: float | None
    delivered_at: float | None
    processed_at: float | None
    expires_at: float | None
    reason: str | None
    channel: str | None

    @classmethod
    def read(cls, row: sqlite3.Row) -> MessageDeliveryRecord:
        """Select explicitly declared fields, never a stored content column."""
        return cls(**{name: row[name] for name in cls.__dataclass_fields__})

    def to_dict(self) -> dict[str, Any]:
        """Return an independent snapshot for tools and status pages."""
        return {**asdict(self), "durable": True}


def create_inbox_table(db: sqlite3.Connection) -> None:
    """Maintain one ordered queue per runtime and deduplicate sender retries."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS agent_inbox (
            seq INTEGER PRIMARY KEY,
            root TEXT NOT NULL,
            runtime TEXT NOT NULL,
            owner TEXT NOT NULL,
            message_id TEXT NOT NULL UNIQUE,
            delivery_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            recipient TEXT NOT NULL,
            session_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            mode TEXT NOT NULL,
            state TEXT NOT NULL,
            source_task_id TEXT,
            target_task_id TEXT,
            accepted_at REAL,
            delivered_at REAL,
            processed_at REAL,
            expires_at REAL,
            reason TEXT,
            channel TEXT,
            digest TEXT NOT NULL,
            body TEXT NOT NULL,
            UNIQUE(root, runtime, owner, kind, delivery_id)
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS agent_inbox_pending
           ON agent_inbox(root, runtime, state, seq)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS agent_inbox_attempt
           ON agent_inbox(target_task_id, state)"""
    )


def expire_runtime_messages(db: sqlite3.Connection, runtime: str) -> None:
    """Retiring a runtime cannot deliver its pending mail to a reused name."""
    db.execute(
        """UPDATE agent_inbox SET state = 'expired', reason = 'recipient_deleted'
           WHERE runtime = ? AND state = 'accepted'""",
        (runtime,),
    )


def settle_task_messages(db: sqlite3.Connection, task: AgentTaskRecord) -> None:
    """Finish attempt-bound delivery and enqueue one immutable parent notice."""
    db.execute(
        """UPDATE agent_inbox SET state = 'expired',
           reason = CASE WHEN expires_at <= ? THEN 'expired' ELSE 'turn_ended' END
           WHERE target_task_id = ? AND state = 'accepted'""",
        (time.time(), task.task_id),
    )
    if task.state == "completed":
        db.execute(
            """UPDATE agent_inbox SET state = 'processed', processed_at = ?
               WHERE target_task_id = ? AND mode = 'follow_up'
               AND state = 'delivered'""",
            (time.time(), task.task_id),
        )
    row = db.execute(
        """SELECT spec FROM agent_runtimes WHERE runtime = ? AND root = ?""",
        (task.runtime_id, task.root_session_id),
    ).fetchone()
    if row is None:
        return
    spec = json.loads(row["spec"])
    if spec.get("single_turn"):
        # The owning workflow receives the result. Never enqueue it as chat.
        return
    parent = spec["parent_agent_id"]
    target = task.parent_task_id
    if target:
        owner = db.execute(
            """SELECT runtime, agent, state,
                      json_extract(record, '$.session_id') AS session
               FROM agent_tasks WHERE root = ? AND task = ?""",
            (task.root_session_id, target),
        ).fetchone()
        if owner is None:
            # No fallback to an agent with the same display name.
            return
        parent = owner["agent"]
        stale = owner["state"] not in ("pending", "running")
    else:
        owner = db.execute(
            """SELECT runtime, json_extract(spec, '$.session_id') AS session
               FROM agent_runtimes WHERE root = ? AND agent = ?""",
            (task.root_session_id, parent),
        ).fetchone()
        # An unbound completion must never land in a newer managed parent task.
        stale = owner is not None
        target = task.parent_turn_id
    runtime = owner["runtime"] if owner else f"root:{parent}"
    session = owner["session"] if owner else task.root_session_id
    if not session:
        return
    observed = ChildExecutionOutcome.from_public(task.outcome.to_dict(public=True))
    body = json.dumps(
        {"child_completion": observed.to_dict(public=True)}, separators=(",", ":")
    )
    db.execute(
        """INSERT INTO agent_inbox
           (root, runtime, owner, message_id, delivery_id, sender, recipient,
            session_id, kind, mode, state, source_task_id, target_task_id,
            accepted_at, digest, body, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'completion', 'message', ?,
                   ?, ?, ?, ?, ?, ?)
           ON CONFLICT(root, runtime, owner, kind, delivery_id) DO NOTHING""",
        (
            task.root_session_id,
            runtime,
            task.runtime_id,
            uuid4().hex,
            task.task_id,
            task.agent_id,
            parent,
            session,
            "expired" if stale else "accepted",
            task.task_id,
            target,
            time.time(),
            hashlib.sha256(body.encode()).hexdigest(),
            body,
            "parent_turn_ended" if stale else None,
        ),
    )


class AgentInbox:
    """Claim, deliver and acknowledge only the selected recipient's own rows."""

    def __init__(self, store: AgentStore, root: str, runtime: str) -> None:
        self.store = store
        self.root = root
        self.runtime = runtime

    def _expire(self, db: sqlite3.Connection) -> None:
        now = time.time()
        if not db.execute(
            """SELECT 1 FROM agent_inbox WHERE root = ? AND runtime = ?
               AND state = 'accepted' AND expires_at <= ? LIMIT 1""",
            (self.root, self.runtime, now),
        ).fetchone():
            return
        db.execute(
            """UPDATE agent_inbox SET state = 'expired', reason = 'expired'
               WHERE root = ? AND runtime = ? AND state = 'accepted'
               AND expires_at IS NOT NULL AND expires_at <= ?""",
            (self.root, self.runtime, now),
        )

    def accept(
        self,
        spec: AgentRuntimeSpec,
        *,
        sender: str,
        owner: str,
        source_task_id: str | None,
        content: str,
        mode: str = "message",
        delivery_id: str | None = None,
        channel: str | None = None,
        expires_in: float | None = None,
        target_task_id: str | None = None,
        allow_queue: bool = True,
    ) -> MessageDeliveryRecord:
        """Return an idempotent receipt, including rejected or expired retries."""
        if self.runtime != spec.runtime_id or self.root != spec.root_session_id:
            raise ValueError("Wrong inbox for recipient")
        if not isinstance(content, str) or not content.strip() or not spec.session_id:
            raise ValueError("Delivery requires content and a recipient session")
        if mode not in ("message", "follow_up", "steer"):
            raise ValueError("Unknown delivery mode")
        if delivery_id is None:
            delivery_id = uuid4().hex
        if not isinstance(delivery_id, str) or not re.fullmatch(
            r"[A-Za-z0-9._:-]{1,128}", delivery_id
        ):
            raise ValueError("Invalid delivery_id")
        if channel is not None and (not isinstance(channel, str) or len(channel) > 128):
            raise ValueError("Invalid message channel")
        if expires_in is not None and (
            type(expires_in) not in (float, int)
            or not math.isfinite(expires_in)
            or expires_in <= 0
        ):
            raise ValueError("expires_in must be a positive duration in seconds")
        if target_task_id is not None and (
            mode != "steer" or not isinstance(target_task_id, str) or not target_task_id
        ):
            raise ValueError("Only steer can target an active task")
        digest = hashlib.sha256(
            json.dumps([mode, content, channel, expires_in, target_task_id]).encode()
        ).hexdigest()
        with self.store.transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            self._expire(db)
            previous = db.execute(
                """SELECT * FROM agent_inbox WHERE root = ? AND runtime = ?
                   AND owner = ? AND kind = 'message' AND delivery_id = ?""",
                (self.root, self.runtime, owner, delivery_id),
            ).fetchone()
            if previous is not None:
                if previous["digest"] != digest:
                    raise ValueError("Conflicting reuse of delivery_id")
                return MessageDeliveryRecord.read(previous)
            recipient = db.execute(
                """SELECT paused, json_extract(spec, '$.session_id') AS session,
                          json_extract(spec, '$.single_turn') AS single_turn
                   FROM agent_runtimes WHERE root = ? AND runtime = ? AND agent = ?""",
                (self.root, self.runtime, spec.agent_id),
            ).fetchone()
            reason = None
            if recipient is None or recipient["session"] != spec.session_id:
                reason = "recipient_unavailable"
            elif recipient["single_turn"]:
                reason = "single_turn"
            elif mode == "follow_up" and recipient["paused"]:
                reason = "recipient_paused"
            elif mode == "follow_up":
                busy = (
                    not allow_queue
                    and db.execute(
                        """SELECT 1 FROM agent_tasks WHERE runtime = ?
                       AND state IN ('queued', 'pending', 'running') LIMIT 1""",
                        (self.runtime,),
                    ).fetchone()
                )
                if busy:
                    reason = "agent_busy"
                else:
                    target_task_id = uuid4().hex
            elif mode == "steer":
                live = db.execute(
                    """SELECT task FROM agent_tasks WHERE root = ? AND runtime = ?
                       AND state = 'running'""",
                    (self.root, self.runtime),
                ).fetchone()
                if live is None or target_task_id not in (None, live["task"]):
                    reason = "task_not_running"
                else:
                    target_task_id = live["task"]
            message_id = uuid4().hex
            now = time.time()
            db.execute(
                """INSERT INTO agent_inbox
                   (root, runtime, owner, message_id, delivery_id, sender, recipient,
                    session_id, kind, mode, state, source_task_id, target_task_id,
                    accepted_at, expires_at, reason, channel, digest, body)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'message', ?, ?, ?, ?, ?, ?, ?,
                           ?, ?, ?)""",
                (
                    self.root,
                    self.runtime,
                    owner,
                    message_id,
                    delivery_id,
                    sender,
                    spec.agent_id,
                    spec.session_id,
                    mode,
                    "rejected" if reason else "accepted",
                    source_task_id,
                    target_task_id,
                    None if reason else now,
                    now + expires_in if expires_in else None,
                    reason,
                    channel,
                    digest,
                    content if not reason else "",
                ),
            )
            return MessageDeliveryRecord.read(
                db.execute(
                    "SELECT * FROM agent_inbox WHERE message_id = ?", (message_id,)
                ).fetchone()
            )

    def history(self, *, limit: int = 20) -> list[MessageDeliveryRecord]:
        """Return bounded, newest-first receipts. Never return stored bodies."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Inbox history limit must be between 1 and 100")
        with self.store.transaction() as db:
            self._expire(db)
            rows = db.execute(
                """SELECT * FROM agent_inbox WHERE root = ? AND runtime = ?
                   ORDER BY seq DESC LIMIT ?""",
                (self.root, self.runtime, limit),
            )
            return [MessageDeliveryRecord.read(row) for row in rows]

    def pending(
        self, session_id: str, task_id: str | None, *, follow_up: bool = False
    ) -> list[tuple[MessageDeliveryRecord, str]]:
        """Read ordered mail exclusively for the selected task or idle runtime."""
        with self.store.transaction() as db:
            self._expire(db)
            rows = db.execute(
                """SELECT * FROM agent_inbox WHERE root = ? AND runtime = ?
                   AND session_id = ? AND state = 'accepted'
                   AND (target_task_id IS NULL OR target_task_id = ?)
                   AND (kind = 'message' OR target_task_id IS ?)
                   AND (mode = 'follow_up') = ? ORDER BY seq""",
                (self.root, self.runtime, session_id, task_id, task_id, follow_up),
            )
            return [(MessageDeliveryRecord.read(row), row["body"]) for row in rows]

    def status(self) -> dict[str, Any]:
        """Report the backlog and latest receipts without message bodies."""
        with self.store.transaction() as db:
            latest = self.history()
            queued = db.execute(
                """SELECT count(*) FROM agent_inbox WHERE root = ?
                   AND runtime = ? AND state = 'accepted'""",
                (self.root, self.runtime),
            ).fetchone()[0]
            last = db.execute(
                """SELECT message_id FROM agent_inbox WHERE root = ? AND runtime = ?
                   AND delivered_at IS NOT NULL ORDER BY delivered_at DESC LIMIT 1""",
                (self.root, self.runtime),
            ).fetchone()
        return {
            "queued_messages": queued,
            "last_delivered_message_id": last[0] if last else None,
            "deliveries": [item.to_dict() for item in latest],
        }

    def dispatch_follow_up(self, message_id: str, task_id: str) -> bool:
        """Only a live, unexpired follow-up can hand a prompt to its child."""
        with self.store.transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            self._expire(db)
            return self.delivered(message_id, task_id)

    def delivered(self, message_id: str, task_id: str | None) -> bool:
        """Acknowledge only after durable placement in the recipient session."""
        with self.store.transaction() as db:
            changed = db.execute(
                """UPDATE agent_inbox SET state = 'delivered', delivered_at = ?,
                   target_task_id = ? WHERE root = ? AND runtime = ? AND message_id = ?
                   AND state = 'accepted'
                   AND (target_task_id IS NULL OR target_task_id = ?)""",
                (time.time(), task_id, self.root, self.runtime, message_id, task_id),
            )
            return changed.rowcount == 1

    def processed(self, message_ids: Iterable[str], task_id: str | None) -> int:
        """Advance only messages delivered to the completed model step."""
        with self.store.transaction() as db:
            changed = db.executemany(
                """UPDATE agent_inbox SET state = 'processed', processed_at = ?
                   WHERE root = ? AND runtime = ? AND message_id = ?
                   AND target_task_id IS ? AND state = 'delivered'""",
                (
                    (time.time(), self.root, self.runtime, message, task_id)
                    for message in message_ids
                ),
            )
            return changed.rowcount
