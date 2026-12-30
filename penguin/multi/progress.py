"""Durable, receipt-scoped child progress with no private conversation data."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from penguin.multi.outcomes import ChildExecutionOutcome

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.multi.records import AgentTaskRecord
    from penguin.multi.store import AgentStore

__all__ = [
    "ChildFeed",
    "ProgressPage",
    "announce_child",
    "child_feed_scope",
    "create_progress_table",
    "execution_ids",
    "read_progress",
    "record_observation",
    "transition_child",
]


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChildFeed:
    """A server-accepted provider turn. Never constructed from tool metadata."""

    root: str
    receipt: str
    provider_execution_id: str
    parent_execution_id: str


@dataclass(frozen=True)
class ProgressPage:
    """A consecutive portion of one provider execution's durable events."""

    events: list[dict[str, Any]]
    active: bool
    more: bool


_CURRENT_FEED: ContextVar[ChildFeed | None] = ContextVar("child_feed", default=None)


def execution_ids() -> tuple[str | None, str | None]:
    """Return only safe server-generated execution identifiers for diagnostics."""
    feed = _CURRENT_FEED.get()
    return (
        (feed.parent_execution_id, feed.provider_execution_id)
        if feed
        else (
            None,
            None,
        )
    )


@contextmanager
def child_feed_scope(root: str, receipt: str) -> Iterator[ChildFeed]:
    """Bind the unique durable claim winner and its asynchronously spawned work."""
    feed = ChildFeed(root, receipt, uuid4().hex, uuid4().hex)
    token = _CURRENT_FEED.set(feed)
    try:
        yield feed
    finally:
        _CURRENT_FEED.reset(token)


def create_progress_table(db: sqlite3.Connection) -> None:
    """Use the same commit as the authoritative task transition."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS agent_progress (
            seq INTEGER PRIMARY KEY,
            event TEXT UNIQUE NOT NULL,
            root TEXT NOT NULL,
            receipt TEXT NOT NULL,
            task TEXT NOT NULL,
            parent TEXT NOT NULL,
            execution TEXT NOT NULL,
            phase TEXT NOT NULL,
            created_ms INTEGER NOT NULL,
            outcome TEXT
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS agent_progress_cursor
           ON agent_progress(root, receipt, seq)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS agent_progress_task
           ON agent_progress(task, seq)"""
    )


def _append(
    db: sqlite3.Connection,
    feed: ChildFeed,
    task: str,
    phase: str,
    outcome: ChildExecutionOutcome | None = None,
) -> None:
    public = None
    if outcome is not None:
        public = json.dumps(
            ChildExecutionOutcome.from_public(outcome.to_dict(public=True)).to_dict(
                public=True
            ),
            separators=(",", ":"),
        )
    db.execute(
        """INSERT INTO agent_progress
           (event, root, receipt, task, parent, execution, phase, created_ms, outcome)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            uuid4().hex,
            feed.root,
            feed.receipt,
            task,
            feed.parent_execution_id,
            feed.provider_execution_id,
            phase,
            time.time_ns() // 1_000_000,
            public,
        ),
    )


def announce_child(db: sqlite3.Connection, record: AgentTaskRecord) -> None:
    """Only register tasks admitted in the accepted request's own tree."""
    feed = _CURRENT_FEED.get()
    if feed is None or feed.root != record.root_session_id:
        return
    if record.parent_task_id:
        feed = ChildFeed(
            feed.root, feed.receipt, feed.provider_execution_id, record.parent_task_id
        )
    _append(db, feed, record.task_id, "announced")
    _append(db, feed, record.task_id, "queued")


def _transition(
    db: sqlite3.Connection,
    root: str,
    task: str,
    phase: str,
    outcome: ChildExecutionOutcome | None = None,
) -> None:
    # Task ownership comes solely from its first committed event. In particular,
    # cancellation and crash recovery need no ambient request context.
    row = db.execute(
        """SELECT root, receipt, parent, execution, phase FROM agent_progress
           WHERE task = ? AND root = ? ORDER BY seq DESC LIMIT 1""",
        (task, root),
    ).fetchone()
    if row is None or row["phase"] in (phase, "terminal", "uncertain"):
        return
    feed = ChildFeed(root, row["receipt"], row["execution"], row["parent"])
    _append(db, feed, task, phase, outcome)


def transition_child(db: sqlite3.Connection, record: AgentTaskRecord) -> None:
    """Publish one running transition or one authoritative local settlement."""
    if record.outcome.terminal_outcome:
        phase = (
            "uncertain"
            if record.outcome.lifecycle == "outcome_uncertain"
            else "terminal"
        )
        _transition(db, record.root_session_id, record.task_id, phase, record.outcome)
    elif record.state == "running":
        _transition(db, record.root_session_id, record.task_id, "running")


def record_observation(
    store: AgentStore, root: str, task: str, phase: Literal["waiting", "checkpoint"]
) -> None:
    """Mark an active child parking for descendants or reaching a safe boundary."""
    feed = _CURRENT_FEED.get()
    if feed is None or feed.root != root:
        return
    try:
        with store.transaction() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if db.execute(
                """SELECT 1 FROM agent_tasks WHERE task = ? AND root = ?
                   AND state = 'running' AND owner_pid = ?""",
                (task, root, os.getpid()),
            ).fetchone():
                _transition(db, root, task, phase)
    except (sqlite3.Error, OSError) as exc:
        # A failed advisory checkpoint must not change execution or slot ownership.
        logger.warning(
            "Child progress unavailable task_id=%s phase=%s cause=%s",
            task,
            phase,
            type(exc).__name__,
        )


def _project(row: sqlite3.Row) -> dict[str, Any]:
    event = {
        "id": row["event"],
        "type": "task.child." + row["phase"],
        "time_ms": row["created_ms"],
        "parent_execution_id": row["parent"],
        "provider_execution_id": row["execution"],
        "child_execution_id": row["task"],
    }
    if row["outcome"] is not None:
        event["outcome"] = ChildExecutionOutcome.from_public(
            json.loads(row["outcome"])
        ).to_dict(public=True)
    return event


def read_progress(
    store: AgentStore,
    root: str,
    receipt: str,
    after: str | None = None,
    *,
    limit: int = 100,
) -> ProgressPage:
    """Read one consistent page. Cursors from other receipts cannot skip work."""
    if not store.path.exists():
        if after:
            raise LookupError("Unknown child progress cursor")
        return ProgressPage([], active=False, more=False)
    with store.transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        position = 0
        if after:
            cursor = db.execute(
                """SELECT seq FROM agent_progress
                   WHERE root = ? AND receipt = ? AND event = ?""",
                (root, receipt, after),
            ).fetchone()
            if cursor is None:
                raise LookupError("Unknown child progress cursor")
            position = cursor["seq"]
        rows = db.execute(
            """SELECT * FROM agent_progress WHERE root = ? AND receipt = ?
               AND seq > ? ORDER BY seq LIMIT ?""",
            (root, receipt, position, limit + 1),
        ).fetchall()
        active = db.execute(
            """SELECT 1 FROM agent_progress AS p
               JOIN agent_tasks AS t ON t.task = p.task AND t.root = p.root
               WHERE p.root = ? AND p.receipt = ? AND p.phase = 'announced'
               AND t.state IN ('queued', 'pending', 'running') LIMIT 1""",
            (root, receipt),
        ).fetchone()
        return ProgressPage(
            [_project(row) for row in rows[:limit]],
            active=active is not None,
            more=len(rows) > limit,
        )
