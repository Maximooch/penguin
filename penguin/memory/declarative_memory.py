"""Compatibility API for the workspace declarative note collection."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from penguin.memory.local_notes import LocalNotes

__all__ = ["DeclarativeMemory"]


class DeclarativeMemory:
    """Make stale writes explicit while retaining the existing list-based API."""

    def __init__(self, file_path: str = "notes/declarative_notes.yml") -> None:
        self.file_path = file_path
        self._store = LocalNotes("declarative", Path(file_path).expanduser().absolute())
        self.notes = self.load_notes()

    def load_notes(self) -> list[dict[str, str]]:
        self._snapshot = self._store.read()
        return deepcopy(self._snapshot)

    def save_notes(self) -> None:
        self._store.replace(self.notes, expected=self._snapshot)
        self._snapshot = deepcopy(self.notes)

    def add_note(self, category: str, content: str) -> None:
        self._store.add(category, content)
        self.notes = self.load_notes()

    def get_notes(self) -> list[dict[str, str]]:
        self.notes = self.load_notes()
        return deepcopy(self.notes)

    def clear_notes(self) -> None:
        self._store.replace([], expected=self._snapshot)
        self._snapshot = []
        self.notes = []
