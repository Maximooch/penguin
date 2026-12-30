"""Compatibility API for the workspace summary note collection."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from penguin.memory.local_notes import LocalNotes

__all__ = ["SummaryNotes"]


class SummaryNotes:
    """Make stale writes explicit while retaining the existing list-based API."""

    def __init__(self, file_path: str = "notes/summary_notes.yml") -> None:
        self.file_path = file_path
        self._store = LocalNotes("summary", Path(file_path).expanduser().absolute())
        self.summaries = self.load_summaries()

    def load_summaries(self) -> list[dict[str, str]]:
        self._snapshot = self._store.read()
        return deepcopy(self._snapshot)

    def save_summaries(self) -> None:
        self._store.replace(self.summaries, expected=self._snapshot)
        self._snapshot = deepcopy(self.summaries)

    def add_summary(self, category: str, content: str) -> None:
        self._store.add(category, content)
        self.summaries = self.load_summaries()

    def get_summaries(self) -> list[dict[str, str]]:
        self.summaries = self.load_summaries()
        return deepcopy(self.summaries)

    def clear_summaries(self) -> None:
        self._store.replace([], expected=self._snapshot)
        self._snapshot = []
        self.summaries = []
