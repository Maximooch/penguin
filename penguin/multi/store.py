"""SQLite storage for durable agent ownership and dispatch records."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from threading import local
from typing import TYPE_CHECKING, Any

from penguin.multi.records import AgentRuntimeSpec, AgentTaskRecord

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
        query = "SELECT spec FROM agent_runtimes"
        args = ()
        if root is not None:
            query += " WHERE root = ?"
            args = (root,)
        with self.transaction() as db:
            return [
                AgentRuntimeSpec.from_dict(json.loads(row["spec"]))
                for row in db.execute(query + " ORDER BY rowid", args)
            ]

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
                                   AND state IN ('pending', 'running'))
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

    def start_task(self, record: AgentTaskRecord, prompt: str) -> None:
        """Claim at most one active task per admitted runtime, across processes."""
        try:
            with self.transaction() as db:
                inserted = db.execute(
                    """INSERT INTO agent_tasks
                        (task, root, runtime, agent, state, owner_pid, record, prompt)
                        SELECT ?, root, runtime, agent, ?, ?, ?, ?
                        FROM agent_runtimes
                        WHERE runtime = ? AND root = ? AND agent = ? AND paused = 0""",
                    (
                        record.task_id,
                        record.state,
                        os.getpid(),
                        json.dumps(record.to_dict()),
                        prompt,
                        record.runtime_id,
                        record.root_session_id,
                        record.agent_id,
                    ),
                )
                if inserted.rowcount != 1:
                    raise ValueError("Agent is paused or no longer registered")
        except sqlite3.IntegrityError as error:
            raise ValueError("Agent already has an active task") from error

    def advance_task(self, record: AgentTaskRecord, result: Any = None) -> bool:
        """Settle once. A delayed callback cannot rewrite a terminal record."""
        if record.state == "pending":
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
                    AND state IN ('pending', 'running')""",
                (
                    record.state,
                    json.dumps(record.to_dict()),
                    raw_result,
                    record.task_id,
                    record.runtime_id,
                    record.root_session_id,
                    os.getpid(),
                ),
            )
            return changed.rowcount == 1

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
        query = "SELECT record FROM agent_tasks WHERE 1"
        params = []
        for key, value in (("root", root), ("agent", agent_id), ("task", task_id)):
            if value is not None:
                query += f" AND {key} = ?"
                params.append(value)
        with self.transaction() as db:
            return [
                AgentTaskRecord.from_dict(json.loads(row["record"]))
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
                "SELECT prompt FROM agent_tasks WHERE runtime = ? AND task = ?",
                (runtime_id, task_id),
            ).fetchone()
        if row is None:
            raise ValueError("Unknown task for this agent runtime")
        return row["prompt"]


def store_for(core: Any) -> AgentStore | None:
    """Use the trusted runtime workspace, never the task's current directory."""
    workspace = getattr(
        getattr(core, "conversation_manager", None), "workspace_path", None
    )
    if isinstance(workspace, (str, Path)) and str(workspace).strip():
        return AgentStore(Path(workspace))
    return None
