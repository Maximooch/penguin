"""Output-as-handle store and ``read_ref`` slice/grep reader for oversized tool outputs.

Implements Penguin's pass-by-reference CWM discipline: oversized tool outputs
are registered under a compact ``ref_id`` handle (bounded LRU in memory with
optional disk artifact fallback) so models receive a bounded preview and pull
only the slices or matching lines they need via ``read_ref``.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional

__all__ = [
    "DEFAULT_READ_REF_LIMIT",
    "MAX_READ_REF_LIMIT",
    "OutputHandle",
    "ToolOutputHandleStore",
    "get_default_output_handle_store",
    "read_ref",
]

DEFAULT_READ_REF_LIMIT = 4_000
MAX_READ_REF_LIMIT = 32_000


@dataclass(frozen=True)
class OutputHandle:
    """Metadata for one stored oversized tool output."""

    ref_id: str
    byte_count: int
    line_count: int
    output_hash: str
    artifact_path: Optional[str] = None
    created_at: float = 0.0


class ToolOutputHandleStore:
    """Thread-safe bounded LRU store backing ``read_ref`` handles."""

    def __init__(self, *, max_entries: int = 256) -> None:
        self._max_entries = max(16, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[OutputHandle, str]] = OrderedDict()

    def register(
        self,
        ref_id: str,
        full_output: str,
        *,
        artifact_path: Optional[str] = None,
        output_hash: str = "",
    ) -> OutputHandle:
        """Store ``full_output`` under ``ref_id`` and return its ``OutputHandle``."""
        text = str(full_output if full_output is not None else "")
        handle = OutputHandle(
            ref_id=ref_id,
            byte_count=len(text.encode("utf-8")),
            line_count=text.count("\n") + (1 if text else 0),
            output_hash=output_hash,
            artifact_path=artifact_path,
            created_at=time.time(),
        )
        with self._lock:
            self._entries[ref_id] = (handle, text)
            self._entries.move_to_end(ref_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return handle

    def _resolve_text(
        self, handle_id: str
    ) -> tuple[Optional[OutputHandle], Optional[str]]:
        key = str(handle_id or "").strip()
        if not key:
            return None, None
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                return entry
        # Disk artifact fallback if caller passed an artifact filepath directly.
        candidate = Path(key)
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
                handle = OutputHandle(
                    ref_id=key,
                    byte_count=len(text.encode("utf-8")),
                    line_count=text.count("\n") + (1 if text else 0),
                    output_hash="",
                    artifact_path=str(candidate),
                )
                return handle, text
            except OSError:
                return None, None
        return None, None

    def read_ref(
        self,
        handle: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_READ_REF_LIMIT,
        grep: Optional[str] = None,
    ) -> dict[str, Any]:
        """Read a character slice or grep-filtered lines from a stored output handle."""
        meta, text = self._resolve_text(handle)
        if meta is None or text is None:
            return {
                "error": f"Unknown or expired output handle: {handle!r}",
                "handle": handle,
            }

        clamped_limit = max(
            1, min(int(limit or DEFAULT_READ_REF_LIMIT), MAX_READ_REF_LIMIT)
        )
        clamped_offset = max(0, int(offset or 0))

        if grep:
            try:
                pattern = re.compile(grep, re.IGNORECASE)
            except re.error:
                pattern = re.compile(re.escape(grep), re.IGNORECASE)
            matches: list[str] = []
            for lineno, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    matches.append(f"{lineno}: {line}")
            joined = "\n".join(matches)
            sliced = joined[clamped_offset : clamped_offset + clamped_limit]
            return {
                "handle": meta.ref_id,
                "mode": "grep",
                "pattern": grep,
                "matched_lines": len(matches),
                "total_chars": len(joined),
                "offset": clamped_offset,
                "returned_chars": len(sliced),
                "has_more": (clamped_offset + len(sliced)) < len(joined),
                "content": sliced,
            }

        sliced = text[clamped_offset : clamped_offset + clamped_limit]
        return {
            "handle": meta.ref_id,
            "mode": "slice",
            "total_chars": len(text),
            "total_lines": meta.line_count,
            "offset": clamped_offset,
            "returned_chars": len(sliced),
            "has_more": (clamped_offset + len(sliced)) < len(text),
            "content": sliced,
        }


@lru_cache(maxsize=1)
def get_default_output_handle_store() -> ToolOutputHandleStore:
    """Return the process-wide default ``ToolOutputHandleStore``."""
    return ToolOutputHandleStore()


def read_ref(
    handle: str,
    *,
    offset: int = 0,
    limit: int = DEFAULT_READ_REF_LIMIT,
    grep: Optional[str] = None,
) -> dict[str, Any]:
    """Read a slice or grep matches from the default ``ToolOutputHandleStore``."""
    return get_default_output_handle_store().read_ref(
        handle, offset=offset, limit=limit, grep=grep
    )
