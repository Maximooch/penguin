"""File boundary for local, non-transferred session prompt preferences."""

from __future__ import annotations

from typing import TYPE_CHECKING

from penguin.system.session_paths import session_path

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["MAX_PREFERENCE_BYTES", "preference_path", "read_preferences"]

MAX_PREFERENCE_BYTES = 256 * 1024


def preference_path(directory: Path, session_id: str) -> Path:
    """Use the session file's own safe namespace, outside transcript indexing."""
    return session_path(directory, session_id, "prompt").absolute()


def read_preferences(path: Path) -> str | None:
    """Read a bounded, ordinary file without following links or reparse points."""
    if not path.exists():
        return None
    from penguin.tools.core.file_reads import read_source_text

    if path.stat().st_size > MAX_PREFERENCE_BYTES:
        raise ValueError("Session preferences exceed the size limit")
    text = read_source_text(path)
    if len(text.encode("utf-8")) > MAX_PREFERENCE_BYTES:
        raise ValueError("Session preferences exceed the size limit")
    return text
