"""SQLite storage for durable agent ownership and dispatch records."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.multi.records import AgentRuntimeSpec

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["AgentStore", "store_for"]


class AgentStore:
    """Keep runtime records out of model-visible messages and replay logs."""

    def __init__(self, workspace: Path) -> None:
        self.path = workspace / "agent-runtime.sqlite3"

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Commit one state transition or roll back every write on failure."""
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
                yield connection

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


def store_for(core: Any) -> AgentStore | None:
    """Use the trusted runtime workspace, never the task's current directory."""
    workspace = getattr(
        getattr(core, "conversation_manager", None), "workspace_path", None
    )
    if isinstance(workspace, (str, Path)) and str(workspace).strip():
        return AgentStore(Path(workspace))
    return None
