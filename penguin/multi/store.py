"""SQLite storage for durable agent ownership and dispatch records."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import local
from typing import TYPE_CHECKING, Any

from penguin.multi.inbox import (
    create_inbox_table,
    expire_runtime_messages,
    settle_task_messages,
)
from penguin.multi.progress import (
    announce_child,
    create_progress_table,
    transition_child,
)
from penguin.multi.records import AgentRuntimeSpec, AgentTaskRecord
from penguin.system.process_owner import owner_has_exited

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["AgentStore", "store_for"]


class AgentStore:
    """Keep runtime records out of model-visible messages and replay logs."""

    def __init__(self, workspace: Path) -> None:
        self.path = workspace / "agent-runtime.sqlite3"
        self._local = local()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Join synchronous nested writes so runtime and task publish together."""
        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS agent_runtimes (
                        root TEXT NOT NULL,
                        agent TEXT NOT NULL,
                        runtime TEXT PRIMARY KEY,
                        parent_execution TEXT NOT NULL,
                        request TEXT,
                        spec TEXT NOT NULL,
                        paused INTEGER NOT NULL DEFAULT 0,
                        UNIQUE(root, agent),
                        UNIQUE(root, parent_execution, request)
                    )"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS agent_tasks (
                        task TEXT PRIMARY KEY,
                        root TEXT NOT NULL,
                        runtime TEXT NOT NULL,
                        agent TEXT NOT NULL,
                        state TEXT NOT NULL,
                        owner_pid INTEGER NOT NULL,
                        record TEXT NOT NULL,
                        prompt TEXT NOT NULL,
                        result TEXT
                    )"""
                )
                connection.execute(
                    """CREATE UNIQUE INDEX IF NOT EXISTS one_live_agent_task
                        ON agent_tasks(runtime) WHERE state IN ('pending', 'running')"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS agent_task_history
                        ON agent_tasks(root, agent)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS agent_cancellations (
                        task TEXT PRIMARY KEY,
                        root TEXT NOT NULL,
                        runtime TEXT NOT NULL
                    )"""
                )
                create_progress_table(connection)
                create_inbox_table(connection)
                self._local.connection = connection
                try:
                    yield connection
                finally:
                    self._local.connection = None

    def add(self, spec: AgentRuntimeSpec) -> None:
        """Commit the runtime and its parent edge together."""
        try:
            with self.transaction() as db:
                db.execute(
                    """INSERT INTO agent_runtimes
                        (root, agent, runtime, parent_execution, request, spec)
                        VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        spec.root_session_id,
                        spec.agent_id,
                        spec.runtime_id,
                        spec.parent_execution_id,
                        spec.request_id,
                        json.dumps(spec.to_dict(), allow_nan=False),
                    ),
                )
        except sqlite3.IntegrityError as error:
            raise ValueError("Agent or spawn request already exists") from error

    def runtimes(self, root: str | None = None) -> list[AgentRuntimeSpec]:
        """List durable records without starting agents or opening sessions."""
        if not self.path.exists():
            return []
        query = "SELECT * FROM agent_runtimes"
        args = ()
        if root is not None:
            query += " WHERE root = ?"
            args = (root,)
        records = []
        with self.transaction() as db:
            for row in db.execute(query + " ORDER BY rowid", args):
                spec = AgentRuntimeSpec.from_dict(json.loads(row["spec"]))
                if (
                    spec.root_session_id != row["root"]
                    or spec.runtime_id != row["runtime"]
                    or spec.agent_id != row["agent"]
                    or spec.parent_execution_id != row["parent_execution"]
                    or spec.request_id != row["request"]
                ):
                    raise ValueError("Invalid saved agent runtime identity")
                records.append(spec)
        return records

    def remove(self, runtime_id: str) -> None:
        """Remove exactly one runtime, even after its display name is reused."""
        with self.transaction() as db:
            db.execute("DELETE FROM agent_runtimes WHERE runtime = ?", (runtime_id,))

    def set_paused(self, runtime_id: str, paused: bool) -> None:
        """Gate new turns on the runtime without changing an in-flight turn."""
        with self.transaction() as db:
            updated = db.execute(
                "UPDATE agent_runtimes SET paused = ? WHERE runtime = ?",
                (int(paused), runtime_id),
            )
            if updated.rowcount != 1:
                raise ValueError("Agent runtime no longer exists")

    def paused(self, runtime_id: str) -> bool:
        """Return authoritative availability, including changes from another CLI."""
        with self.transaction() as db:
            row = db.execute(
                "SELECT paused FROM agent_runtimes WHERE runtime = ?", (runtime_id,)
            ).fetchone()
        if row is None:
            raise ValueError("Agent runtime no longer exists")
        return bool(row["paused"])

    def archive(self, spec: AgentRuntimeSpec) -> None:
        """Retire an idle leaf runtime without erasing conversations or attempts."""
        with self.transaction() as db:
            retired = db.execute(
                """DELETE FROM agent_runtimes
                   WHERE runtime = ? AND root = ? AND agent = ?
                   AND NOT EXISTS (SELECT 1 FROM agent_tasks WHERE runtime = ?
                                   AND state IN ('queued', 'pending', 'running'))
                   AND NOT EXISTS (SELECT 1 FROM agent_runtimes WHERE root = ?
                                   AND json_extract(spec, '$.parent_agent_id') = ?)""",
                (
                    spec.runtime_id,
                    spec.root_session_id,
                    spec.agent_id,
                    spec.runtime_id,
                    spec.root_session_id,
                    spec.agent_id,
                ),
            )
            if retired.rowcount != 1:
                raise ValueError("Agent has active tasks, children or no longer exists")
            expire_runtime_messages(db, spec.runtime_id)
            if spec.environment_id:
                # Local CLI and live controls share this idle-leaf guard. A
                # failed checkout retirement rolls back the runtime deletion.
                from penguin.multi.environments import close_checkout

                close_checkout(self.path.parent, spec)

    def start_task(self, record: AgentTaskRecord, prompt: str) -> None:
        """Claim at most one active task per admitted runtime, across processes."""
        try:
            with self.transaction() as db:
                if record.state != "queued":
                    # A different server may own the oldest waiting follow-up.
                    # Reserve the write lock before checking for an idle gap.
                    if not db.in_transaction:
                        db.execute("BEGIN IMMEDIATE")
                    if db.execute(
                        """SELECT 1 FROM agent_tasks
                           WHERE runtime = ? AND state = 'queued' LIMIT 1""",
                        (record.runtime_id,),
                    ).fetchone():
                        raise ValueError("Agent is busy with queued work")
                inserted = db.execute(
                    """INSERT INTO agent_tasks
                        (task, root, runtime, agent, state, owner_pid, record, prompt)
                        SELECT ?, root, runtime, agent, ?, ?, ?, ?
                        FROM agent_runtimes
                        WHERE runtime = ? AND root = ? AND agent = ? AND paused = 0
                          AND (COALESCE(json_extract(spec,'$.single_turn'),0) = 0
                               OR json_extract(spec,'$.initial_task_id') = ?)""",
                    (
                        record.task_id,
                        record.state,
                        os.getpid(),
                        json.dumps(record.to_dict()),
                        prompt,
                        record.runtime_id,
                        record.root_session_id,
                        record.agent_id,
                        record.task_id,
                    ),
                )
                if inserted.rowcount != 1:
                    raise ValueError("Agent is paused or no longer registered")
                announce_child(db, record)
        except sqlite3.IntegrityError as error:
            raise ValueError("Agent already has an active task") from error

    def promote_queued(self, record: AgentTaskRecord) -> bool:
        """Move only the oldest eligible follow-up into the single active slot."""
        if record.state != "pending":
            raise ValueError("Only a pending record can claim the active slot")
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE agent_tasks AS item SET state = 'pending', record = ?
                   WHERE item.task = ? AND item.runtime = ? AND item.root = ?
                   AND item.state = 'queued' AND item.owner_pid = ?
                   AND EXISTS (SELECT 1 FROM agent_runtimes
                               WHERE runtime = item.runtime AND paused = 0)
                   AND NOT EXISTS (SELECT 1 FROM agent_tasks AS prior
                       WHERE prior.runtime = item.runtime AND (
                           prior.state IN ('pending', 'running') OR
                           (prior.state = 'queued' AND prior.rowid < item.rowid)))
                   AND NOT EXISTS (SELECT 1 FROM agent_cancellations
                                   WHERE task = item.task)""",
                (
                    json.dumps(record.to_dict()),
                    record.task_id,
                    record.runtime_id,
                    record.root_session_id,
                    os.getpid(),
                ),
            )
            return changed.rowcount == 1

    def advance_task(self, record: AgentTaskRecord, result: Any = None) -> bool:
        """Settle once. A delayed callback cannot rewrite a terminal record."""
        if record.state in ("queued", "pending"):
            return False
        raw_result = (
            json.dumps(result, ensure_ascii=False, default=str)
            if result is not None
            else None
        )
        with self.transaction() as db:
            changed = db.execute(
                """UPDATE agent_tasks SET state = ?, record = ?, result = ?
                    WHERE task = ? AND runtime = ? AND root = ? AND owner_pid = ?
                    AND (state IN ('pending', 'running')
                         OR (state = 'queued' AND ?))""",
                (
                    record.state,
                    json.dumps(record.to_dict()),
                    raw_result,
                    record.task_id,
                    record.runtime_id,
                    record.root_session_id,
                    os.getpid(),
                    bool(record.outcome.terminal_outcome),
                ),
            )
            if changed.rowcount:
                transition_child(db, record)
            if changed.rowcount and record.outcome.terminal_outcome:
                settle_task_messages(db, record)
                db.execute(
                    "DELETE FROM agent_cancellations WHERE task = ?", (record.task_id,)
                )
            return changed.rowcount == 1

    def request_cancel(self, root: str, task_id: str) -> bool:
        """Queue an idempotent request against exactly one live attempt."""
        with self.transaction() as db:
            db.execute(
                """INSERT OR IGNORE INTO agent_cancellations (task, root, runtime)
                   SELECT task, root, runtime FROM agent_tasks
                   WHERE task = ? AND root = ?
                   AND state IN ('queued', 'pending', 'running')""",
                (task_id, root),
            )
            return (
                db.execute(
                    "SELECT 1 FROM agent_cancellations WHERE task = ? AND root = ?",
                    (task_id, root),
                ).fetchone()
                is not None
            )

    def controls(self, root: str) -> tuple[set[str], set[str]]:
        """Read live generations and cancellation requests in a single snapshot."""
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            db.execute("BEGIN")
            runtimes = db.execute(
                "SELECT runtime FROM agent_runtimes WHERE root = ?", (root,)
            )
            cancellations = db.execute(
                """SELECT task FROM agent_cancellations WHERE root = ?
                   UNION ALL
                   SELECT t.task FROM agent_inbox AS i
                   JOIN agent_tasks AS t ON t.task = i.target_task_id
                   WHERE i.root = ? AND i.mode = 'follow_up'
                     AND i.state IN ('accepted', 'expired')
                     AND i.expires_at <= ?
                     AND t.state IN ('queued', 'pending', 'running')""",
                (root, root, time.time()),
            )
            return {row[0] for row in runtimes}, {row[0] for row in cancellations}

    @staticmethod
    def _read_task(row: sqlite3.Row) -> AgentTaskRecord:
        record = AgentTaskRecord.from_dict(json.loads(row["record"]))
        if (
            record.task_id != row["task"]
            or record.root_session_id != row["root"]
            or record.agent_id != row["agent"]
            or record.runtime_id != row["runtime"]
            or record.state != row["state"]
            or record.outcome.task_id != record.task_id
            or record.outcome.agent_id != record.agent_id
            or record.outcome.state != record.state
        ):
            raise ValueError("Invalid saved agent task identity")
        return record

    def settle_interrupted(self, root: str | None = None) -> int:
        """Mark dead local owners uncertain. Never replay or evict a live worker."""
        if not self.path.exists():
            return 0
        query = (
            "SELECT * FROM agent_tasks WHERE state IN ('queued', 'pending', 'running')"
        )
        args = ()
        if root is not None:
            query += " AND root = ?"
            args = (root,)
        count = 0
        with self.transaction() as db:
            for row in db.execute(query, args).fetchall():
                task = self._read_task(row)
                owner = task.process_owner
                if (
                    not isinstance(owner, dict)
                    or owner.get("pid") != row["owner_pid"]
                    or not owner_has_exited(owner)
                ):
                    continue
                queued = task.state == "queued"
                state = "cancelled" if queued else "unknown"
                outcome = replace(
                    task.outcome,
                    state=state,
                    terminal_outcome=state,
                    lifecycle="cancelled" if queued else "outcome_uncertain",
                    evidence_ref=f"agent-task:{task.task_id}",
                    error={
                        "code": "owner_exited_before_dispatch"
                        if queued
                        else "owner_exited",
                        "retryable": False,
                    },
                )
                settled = replace(
                    task, state=state, outcome=outcome, ended_at=time.time()
                )
                changed = db.execute(
                    """UPDATE agent_tasks SET state = ?, record = ?
                       WHERE task = ? AND root = ? AND runtime = ? AND owner_pid = ?
                       AND state = ? AND record = ?""",
                    (
                        state,
                        json.dumps(settled.to_dict()),
                        row["task"],
                        row["root"],
                        row["runtime"],
                        row["owner_pid"],
                        row["state"],
                        row["record"],
                    ),
                )
                if changed.rowcount:
                    transition_child(db, settled)
                    settle_task_messages(db, settled)
                    db.execute(
                        "DELETE FROM agent_cancellations WHERE task = ?", (row["task"],)
                    )
                count += changed.rowcount
        return count

    def tasks(
        self,
        root: str | None = None,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> list[AgentTaskRecord]:
        """List safe snapshots, retaining prior turns after agent reuse."""
        if not self.path.exists():
            return []
        query = (
            "SELECT task, root, agent, runtime, state, record FROM agent_tasks WHERE 1"
        )
        params = []
        for key, value in (("root", root), ("agent", agent_id), ("task", task_id)):
            if value is not None:
                query += f" AND {key} = ?"
                params.append(value)
        with self.transaction() as db:
            return [
                self._read_task(row)
                for row in db.execute(query + " ORDER BY rowid", params)
            ]

    def evidence(self, root: str, task_id: str) -> Any:
        """Load a full result only for an explicitly selected task on this root."""
        with self.transaction() as db:
            row = db.execute(
                "SELECT result FROM agent_tasks WHERE root = ? AND task = ?",
                (root, task_id),
            ).fetchone()
        if row is None:
            raise ValueError("Unknown task in this agent tree")
        return json.loads(row["result"]) if row["result"] is not None else None

    def task_prompt(self, runtime_id: str, task_id: str) -> str:
        """Read the original assignment for an explicit same-runtime restart."""
        with self.transaction() as db:
            row = db.execute(
                """SELECT task, root, agent, runtime, state, record, prompt
                   FROM agent_tasks WHERE runtime = ? AND task = ?""",
                (runtime_id, task_id),
            ).fetchone()
        if row is None:
            raise ValueError("Unknown task for this agent runtime")
        record = self._read_task(row)
        if hashlib.sha256(row["prompt"].encode()).hexdigest() != record.prompt_digest:
            raise ValueError("Saved assignment no longer matches the original prompt")
        return row["prompt"]


def store_for(core: Any) -> AgentStore | None:
    """Use the trusted runtime workspace, never the task's current directory."""
    workspace = getattr(
        getattr(core, "conversation_manager", None), "workspace_path", None
    )
    if isinstance(workspace, (str, Path)) and str(workspace).strip():
        return AgentStore(Path(workspace))
    return None
