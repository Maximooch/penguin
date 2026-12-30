"""Compatibility API for declarative notes in one explicit workspace."""

from __future__ import annotations

from pathlib import Path

from penguin.memory.declarative_memory import DeclarativeMemory
from penguin.memory.local_notes import LocalNotes

__all__ = ["DeclarativeMemoryTool"]


class DeclarativeMemoryTool:
    """Keep note contents and private paths out of logs and result messages."""

    def __init__(self, workspace: Path | str | None = None) -> None:
        if workspace is None:
            from penguin.config import get_workspace_root

            workspace = get_workspace_root()
        store = LocalNotes.for_workspace(Path(workspace), "declarative")
        self.declarative_memory = DeclarativeMemory(str(store.path))

    def add_note(self, category: str, content: str) -> str:
        self.declarative_memory.add_note(category, content)
        return "Declarative note saved."

    def get_notes(self) -> list[dict[str, str]]:
        return self.declarative_memory.get_notes()
