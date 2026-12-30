"""Human-editable workspace notes with explicit content identities."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal

import yaml

from penguin.memory.local_store import LocalTextFile

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["LocalNotes", "Note", "NoteKind", "workspace_notes"]

NoteKind = Literal["declarative", "summary"]
_FILES: dict[NoteKind, str] = {
    "declarative": "declarative_notes.yml",
    "summary": "summary_notes.yml",
}
_MAX_FILE = 1024 * 1024
_MAX_ROWS = 2048
_MAX_CONTENT = 8192
_MAX_CATEGORY = 128
_INVALID = "Expected a bounded YAML list of plain category and content records"


def _validate(row: dict[str, str]) -> None:
    for key, limit in (("category", _MAX_CATEGORY), ("content", _MAX_CONTENT)):
        value = row.get(key)
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > limit
            or "\x00" in value
        ):
            raise ValueError(_INVALID)


def _records(text: str | None) -> list[dict[str, str]]:
    """Parse a shallow data-only subset. Errors never quote the input."""
    if not text or not text.strip():
        return []
    try:
        if any(
            getattr(event, "anchor", None)
            for event in yaml.parse(text, Loader=yaml.BaseLoader)
        ):
            raise ValueError(_INVALID)
        root = yaml.compose(text, Loader=yaml.BaseLoader)
    except (yaml.YAMLError, RecursionError, UnicodeError):
        raise ValueError(_INVALID) from None
    if root is None:  # Comments only.
        return []
    if (
        not isinstance(root, yaml.SequenceNode)
        or root.tag != "tag:yaml.org,2002:seq"
        or len(root.value) > _MAX_ROWS
    ):
        raise ValueError(_INVALID)
    rows = []
    for mapping in root.value:
        if (
            not isinstance(mapping, yaml.MappingNode)
            or mapping.tag != "tag:yaml.org,2002:map"
            or len(mapping.value) > 16
        ):
            raise ValueError(_INVALID)
        row = {}
        for key, value in mapping.value:
            if (
                not isinstance(key, yaml.ScalarNode)
                or not isinstance(value, yaml.ScalarNode)
                or key.tag != "tag:yaml.org,2002:str"
                or value.tag != "tag:yaml.org,2002:str"
                or key.value in row
            ):
                raise ValueError(_INVALID)
            row[key.value] = value.value
        _validate(row)
        rows.append(row)
    return rows


def _dump(rows: list[dict[str, str]]) -> str:
    text = yaml.safe_dump(rows, allow_unicode=True, sort_keys=False)
    _records(text)
    return text


@dataclass(frozen=True, slots=True)
class Note:
    """Only these operator-selected text fields may be recalled."""

    kind: NoteKind
    category: str = field(repr=False)
    content: str = field(repr=False)

    @property
    def id(self) -> str:
        encoded = json.dumps([self.kind, self.category, self.content]).encode()
        return hashlib.sha256(b"penguin-note-v1\0" + encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class LocalNotes:
    """Re-read authoritative YAML on each operation, including after manual edits."""

    kind: NoteKind
    path: Path

    @classmethod
    def for_workspace(cls, workspace: Path, kind: NoteKind) -> LocalNotes:
        """Map a known note kind to its fixed file, never a caller-selected path."""
        return cls(kind, workspace.expanduser().absolute() / "notes" / _FILES[kind])

    @property
    def store(self) -> LocalTextFile:
        return LocalTextFile(self.path.expanduser().absolute(), _MAX_FILE)

    def read(self) -> list[dict[str, str]]:
        return _records(self.store.read())

    def add(self, category: str, content: str) -> bool:
        """Append one unique note. Preserve comments on ordinary block lists."""
        row = {"category": category, "content": content}
        _validate(row)
        if self.kind == "summary":
            row["timestamp"] = datetime.now(timezone.utc).isoformat()

        def append(text: str | None) -> str | None:
            rows = _records(text)
            if any(
                item["category"] == category and item["content"] == content
                for item in rows
            ):
                return None
            if len(rows) >= _MAX_ROWS:
                raise ValueError("Local note limit reached")
            # Preserve formatting of the usual editable block list. A valid
            # flow list or terminated YAML document needs a complete rewrite.
            extra = _dump([row])
            if text:
                combined = text + ("" if text.endswith("\n") else "\n") + extra
                try:
                    if _records(combined) == [*rows, row]:
                        return combined
                except ValueError:
                    pass
            return _dump([*rows, row])

        return self.store.modify(append)

    def replace(
        self, rows: list[dict[str, str]], *, expected: list[dict[str, str]]
    ) -> None:
        """Reject stale bulk saves rather than erasing another writer's notes."""

        def update(text: str | None) -> str:
            if _records(text) != expected:
                raise ValueError("Notes changed. Reload before saving.")
            return _dump(rows)

        self.store.modify(update)


def workspace_notes(workspace: Path) -> tuple[Note, ...]:
    """Return each current content identity once in file order."""
    notes = {}
    for kind in _FILES:
        for row in LocalNotes.for_workspace(workspace, kind).read():
            item = Note(kind, row["category"], row["content"])
            notes[item.id] = item
    return tuple(notes.values())
