"""Session- and agent-scoped handles for retrieving bounded tool output slices."""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

from penguin.tools.process_tools import process_owner

__all__ = [
    "DEFAULT_READ_REF_LIMIT",
    "MAX_READ_REF_LIMIT",
    "OutputHandle",
    "OutputOwner",
    "ToolOutputHandleStore",
    "current_output_owner",
    "get_default_output_handle_store",
    "read_ref",
]

DEFAULT_READ_REF_LIMIT = 4_000
MAX_READ_REF_LIMIT = 32_000

OutputOwner = tuple[str, str]


def current_output_owner(session_id: str = "") -> OutputOwner:
    """Use trusted execution identity, with a session fallback for offline replay."""
    from penguin.system.execution_context import get_current_execution_context_dict

    context = get_current_execution_context_dict()
    if session_id and not (context.get("session_id") or context.get("conversation_id")):
        context["session_id"] = session_id
    return process_owner(context)


@dataclass(frozen=True)
class OutputHandle:
    """Metadata for one stored oversized tool output."""

    ref_id: str
    byte_count: int
    line_count: int
    output_hash: str
    artifact_path: str | None = None
    created_at: float = 0.0


@dataclass(frozen=True)
class _Entry:
    handle: OutputHandle
    text: str | None = None
    file_identity: tuple[int, int] | None = None


class ToolOutputHandleStore:
    """Bounded registry keyed by trusted owner and opaque handle."""

    def __init__(self, *, max_entries: int = 256) -> None:
        self._max_entries = max(16, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[OutputOwner, str], _Entry] = OrderedDict()

    def _put(self, owner: OutputOwner, entry: _Entry) -> OutputHandle:
        key = (owner, entry.handle.ref_id)
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return entry.handle

    def register(
        self,
        ref_id: str,
        full_output: str,
        *,
        artifact_path: str | None = None,
        output_hash: str = "",
        owner: OutputOwner | None = None,
    ) -> OutputHandle:
        """Store a snapshot. Artifact metadata never grants filesystem access."""
        text = str(full_output if full_output is not None else "")
        handle = OutputHandle(
            ref_id=ref_id,
            byte_count=len(text.encode("utf-8")),
            line_count=text.count("\n") + (1 if text else 0),
            output_hash=output_hash,
            artifact_path=artifact_path,
            created_at=time.time(),
        )
        return self._put(owner or current_output_owner(), _Entry(handle, text))

    def register_process_log(
        self,
        ref_id: str,
        *,
        owner: OutputOwner,
        path: str,
        identity: tuple[int, int],
    ) -> OutputHandle:
        """Bind a live log to the identity captured from its creation descriptor."""
        handle = OutputHandle(ref_id, 0, 0, "", path, time.time())
        return self._put(owner, _Entry(handle, file_identity=identity))

    def _entry(self, ref_id: str, owner: OutputOwner | None) -> _Entry | None:
        key = (owner or current_output_owner(), str(ref_id or "").strip())
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def lookup(
        self, ref_id: str, *, owner: OutputOwner | None = None
    ) -> OutputHandle | None:
        """Inspect registered metadata without reading any output or paths."""
        entry = self._entry(ref_id, owner)
        return entry.handle if entry else None

    def alias(self, ref_id: str, alias: str) -> None:
        """Keep legacy call-ID reads without shadowing issued references."""
        if alias == ref_id or alias.startswith(("output_", "process_")):
            return
        owner = current_output_owner()
        entry = self._entry(ref_id, owner)
        if entry is not None and entry.text is not None:
            self._put(owner, replace(entry, handle=replace(entry.handle, ref_id=alias)))

    def _resolve_text(
        self, handle_id: str, owner: OutputOwner | None
    ) -> tuple[OutputHandle | None, str | None]:
        entry = self._entry(handle_id, owner)
        if entry is None:
            return None, None
        if entry.text is not None:
            return entry.handle, entry.text
        path = entry.handle.artifact_path
        if not path or entry.file_identity is None:
            return None, None
        # Never interpret a model-supplied handle as a path. Verify the opened
        # descriptor itself so replacing a log cannot redirect future reads.
        flags = os.O_RDONLY
        for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
            flags |= getattr(os, flag, 0)
        try:
            with os.fdopen(
                os.open(path, flags), "r", encoding="utf-8", errors="replace"
            ) as source:
                info = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or not info.st_ino
                    or (info.st_dev, info.st_ino) != entry.file_identity
                ):
                    return None, None
                from penguin.tools.process_runtime import MAX_LOG_CHARS

                text = source.read(MAX_LOG_CHARS)
        except OSError:
            return None, None
        return replace(
            entry.handle,
            byte_count=len(text.encode("utf-8")),
            line_count=text.count("\n") + bool(text),
        ), text

    def read_ref(
        self,
        handle: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_READ_REF_LIMIT,
        grep: str | None = None,
        owner: OutputOwner | None = None,
    ) -> dict[str, Any]:
        """Read a character slice or grep-filtered lines from a stored output handle."""
        meta, text = self._resolve_text(handle, owner)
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
    grep: str | None = None,
    owner: OutputOwner | None = None,
) -> dict[str, Any]:
    """Read a slice or grep matches from the default ``ToolOutputHandleStore``."""
    return get_default_output_handle_store().read_ref(
        handle, offset=offset, limit=limit, grep=grep, owner=owner
    )
