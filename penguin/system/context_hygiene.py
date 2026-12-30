"""One discovery policy for current project context and deliberately scoped history."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["context_priority", "excluded_context"]

_HISTORICAL = frozenset(
    {
        "archive",
        "archives",
        "backup",
        "backups",
        "docs_cache",
        "journal",
        "sessions",
        "session_dumps",
        "logs",
        "server-logs",
        "generated",
        "media",
    }
)
_PREFERRED = {
    "architecture": 0,
    "tasks": 1,
    "rationale": 2,
    "process": 3,
    "memory.md": 4,
}
_GENERATED = re.compile(
    r"\.(?:bak|backup|log|dump)(?:[._-]|$)|^session[_-]dump(?:[._-]|$)"
    r"|^(?:session|conversation|transcript)[_-](?:\d|[a-f0-9]{8,}(?:[._-]|$))"
    r"|\.(?:png|jpeg|jpg|gif|webp|mp4|mov|webm|wav|mp3|ogg|m4a|zip|tar|gz|jsonl)$"
    r"|~$"
)


def _within_context(path: Path) -> tuple[str, ...]:
    parts = tuple(part.casefold() for part in path.parts)
    if "context" not in parts:
        return ()
    return parts[parts.index("context") + 1 :]


def excluded_context(path: Path, *, selected_root: Path | None = None) -> bool:
    """Hide historical/generated context from broad scans, never from direct reads.

    Selecting an archive itself permits searching it. An unrelated directory
    named archive in ordinary source code remains unaffected.
    """
    parts = _within_context(path)
    if not parts:
        return False
    if selected_root is not None and path.is_relative_to(selected_root):
        selected = _within_context(selected_root)
        if any(part in _HISTORICAL for part in selected):
            return False
    return any(part in _HISTORICAL for part in parts) or bool(
        _GENERATED.search(parts[-1])
    )


def context_priority(path: Path) -> int:
    """Break relevance ties in favor of maintained references and current tasks."""
    parts = _within_context(path)
    return _PREFERRED.get(parts[0], 5) if parts else 5
