"""View-only lookup of persisted Penguin conversation JSON files.

The archive, not SessionManager's mutable session cache/index, is the source of
truth. In particular, load_session can change current_session and restore backups.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context
from penguin.system.session_paths import is_indirect_path, is_session_id
from penguin.tools.core.archive_cache import ArchiveCache
from penguin.tools.core.archive_index import build_index, load_plan
from penguin.tools.core.archive_query import (
    ArchiveQuery,
    MessageWindow,
    archive_text,
    bounded_limit,
    visible,
)
from penguin.tools.core.file_reads import (
    open_no_follow as _open_archive_file,
    pin_source_directory,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["clear_index", "open_session", "refresh_index", "search"]

_MAX_TEXT = 4000
_MAX_SESSION_BYTES = 16 * 1024 * 1024


def _session_files(
    root: Path, agent_id: str | None = None
) -> Iterator[tuple[str | None, Path]]:
    """Yield root/child session candidates without following listed symlinks.

    Args:
        root: Archive conversations directory.
        agent_id: Optional child-agent directory name.

    Yields:
        Agent name (or None) and candidate JSON file path.

    Raises:
        ValueError: If the agent identifier is invalid.
    """
    if agent_id == "":
        agent_id = None  # Optional native-tool string fields can arrive empty.
    if agent_id is not None and not is_session_id(agent_id):
        raise ValueError("Invalid agent_id")
    if is_indirect_path(root.parent) or is_indirect_path(root) or not root.is_dir():
        return
    directories = [(None, root)] if agent_id is None else []
    if agent_id is None:
        directories.extend(
            (child.name, child)
            for child in root.iterdir()
            if is_session_id(child.name)
            and not is_indirect_path(child)
            and child.is_dir()
        )
    else:
        child = root / agent_id
        if not is_indirect_path(child) and child.is_dir():
            directories = [(agent_id, child)]
        else:
            directories = []
    for agent, directory in directories:
        for path in directory.glob("*.json"):
            if (
                is_session_id(path.stem)
                and not is_indirect_path(path)
                and path.is_file()
            ):
                yield agent, path


def _read_bytes(root: Path, path: Path) -> tuple[bytearray | None, bool]:
    """Read bounded JSON through no-follow directory and file descriptors.

    Args:
        root: Configured archive directory.
        path: Candidate root or direct-child session path.

    Returns:
        Stable bytes (if any) and whether the file exceeded the size cap.
    """
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return None, False
    if (
        len(parts) not in (1, 2)
        or (len(parts) == 2 and not is_session_id(parts[0]))
        or not parts[-1].endswith(".json")
        or not is_session_id(path.stem)
    ):
        return None, False
    try:
        with _open_archive_file(path) as fd:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None, False
            if info.st_size > _MAX_SESSION_BYTES:
                return None, True
            raw = bytearray()
            while len(raw) <= _MAX_SESSION_BYTES:
                chunk = os.read(fd, _MAX_SESSION_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > _MAX_SESSION_BYTES:
                return None, True
            after = os.fstat(fd)
            if (
                len(raw) != info.st_size
                or info.st_mtime_ns != after.st_mtime_ns
                or after.st_nlink != 1
                or (os.name != "nt" and not os.path.samestat(info, path.lstat()))
            ):
                return None, False
            return raw, False
    except (OSError, ValueError):
        return None, False


def _decode(path: Path, raw: bytearray) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
        if (
            isinstance(data, dict)
            and isinstance(data.get("messages"), list)
            and data.get("id", path.stem) == path.stem
        ):
            return data
    except (ValueError, RecursionError):
        return None
    return None


def _local_root(workspace: str | Path, *, maintenance: bool = False) -> Path:
    if approval_owner() is not None or (
        maintenance and get_current_execution_context() is not None
    ):
        raise PermissionError("Archive maintenance requires a local operator")
    return Path(workspace).expanduser().absolute() / "conversations"


def refresh_index(workspace: str | Path) -> dict[str, int]:
    """Explicitly rebuild the private, derived search index from JSON files."""
    root = _local_root(workspace, maintenance=True)
    skipped = 0

    def sources() -> Iterator[tuple[str, bytes, list[Any]]]:
        nonlocal skipped
        with pin_source_directory(root):
            for _, path in _session_files(root):
                raw, _oversized = _read_bytes(root, path)
                data = _decode(path, raw) if raw is not None else None
                if raw is None or data is None:
                    skipped += 1
                    continue
                yield (
                    path.relative_to(root).as_posix(),
                    hashlib.sha256(raw).digest(),
                    data["messages"],
                )

    result = build_index(root, sources())
    result["skipped"] += skipped
    return result


def clear_index(workspace: str | Path) -> bool:
    """Remove only this workspace's derived search index and key."""
    root = _local_root(workspace, maintenance=True)
    return ArchiveCache.for_root(root).clear()


def _label(value: Any, limit: int = 256) -> str | None:
    """Select bounded strings, never arbitrary metadata objects."""
    return value[:limit] if isinstance(value, str) else None


def _session_details(
    agent: str | None, path: Path, data: dict[str, Any]
) -> dict[str, Any]:
    metadata = data.get("metadata")
    return {
        "session_id": path.stem,
        "agent_id": agent,
        "path": str(path),
        "title": _label(metadata.get("title")) if isinstance(metadata, dict) else None,
        "created_at": _label(data.get("created_at")),
        "updated_at": _label(data.get("updated_at") or data.get("last_active")),
    }


def _matches(
    root: Path, session_id: str, agent_id: str | None
) -> Iterator[tuple[str | None, Path]]:
    """Yield candidates for a validated session identifier.

    Raises:
        ValueError: If the session or agent identifier is invalid.
    """
    if not is_session_id(session_id):
        raise ValueError("Invalid session_id")
    for agent, path in _session_files(root, agent_id):
        if path.stem == session_id:
            yield agent, path


def search(
    workspace: str | Path,
    query: str,
    limit: int = 10,
    agent_id: str | None = None,
    session_id: str | None = None,
    case_sensitive: bool = False,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    roles: list[str] | None = None,
) -> dict[str, Any]:
    """Find literal matches in visible user and assistant messages.

    ISO bounds include both endpoints. A date without a time spans the whole
    UTC day. An undated message inherits the session creation time. Ties
    after count and density favor more recently written transcripts, then
    the stable archive path and original message position.
    """
    criteria = ArchiveQuery.parse(
        query,
        case_sensitive=case_sensitive,
        roles=roles,
        date_from=date_from,
        date_to=date_to,
    )
    root = _local_root(workspace)
    files = (
        _matches(root, session_id, agent_id)
        if session_id
        else _session_files(root, agent_id)
    )
    skipped_large = 0
    count = bounded_limit(limit)
    plan = load_plan(root, criteria.needle)

    def candidates() -> Iterator[tuple[tuple[float, int, str, int], dict[str, Any]]]:
        nonlocal skipped_large
        for agent, path in files:
            raw, too_large = _read_bytes(root, path)
            skipped_large += too_large
            if raw is None:
                continue
            selected = (
                plan.candidates(path.relative_to(root).as_posix(), raw)
                if plan
                else None
            )
            if selected is not None and not selected:
                continue
            data = _decode(path, raw)
            if data is None:
                continue
            try:
                modified = path.lstat().st_mtime_ns
            except OSError:
                continue
            details = _session_details(agent, path, data)
            for index, message in enumerate(data["messages"]):
                if selected is not None and index not in selected:
                    continue
                hit = criteria.match(message, details["created_at"])
                if hit is None:
                    continue
                score, matches, excerpt = hit
                yield (
                    (-score, -modified, str(path), index),
                    {
                        **details,
                        "message_index": index,
                        "message_id": _label(message.get("id")),
                        "role": message["role"],
                        "timestamp": _label(message.get("timestamp")),
                        "match_count": matches,
                        "score": score,
                        "excerpt": excerpt,
                    },
                )

    ranked = heapq.nsmallest(count + 1, candidates(), key=lambda row: row[0])
    return {
        "results": [row for _, row in ranked[:count]],
        "truncated": len(ranked) > count,
        "skipped_large": skipped_large,
    }


def open_session(
    workspace: str | Path,
    session_id: str,
    agent_id: str | None = None,
    message_start: int = 0,
    limit: int | None = None,
    *,
    message_end: int | None = None,
    around_message: int | None = None,
    context_messages: int = 5,
    include_metadata: bool = True,
) -> dict[str, Any]:
    """Read a bounded page, optionally centered on a raw message index.

    The end of an explicit range is exclusive. Centered windows include the
    anchor, with up to 14 messages on each side. Internal messages retain
    their index but never expose their payload or routing fields.
    """
    if not isinstance(include_metadata, bool):
        raise ValueError("include_metadata must be a boolean")
    root = _local_root(workspace)
    matches = list(_matches(root, session_id, agent_id))
    if not matches:
        return {"error": "session_not_found", "session_id": session_id}
    if len(matches) > 1:
        return {
            "error": "ambiguous_session_id",
            "session_id": session_id,
            "agent_ids": [agent for agent, _ in matches],
        }
    agent, path = matches[0]
    raw, too_large = _read_bytes(root, path)
    data = _decode(path, raw) if raw is not None else None
    if too_large:
        return {
            "error": "session_too_large",
            "session_id": session_id,
            "max_bytes": _MAX_SESSION_BYTES,
        }
    if data is None:
        return {"error": "unreadable_session", "session_id": session_id}
    records = data["messages"]
    window = MessageWindow.select(
        len(records),
        message_start=message_start,
        message_end=message_end,
        around_message=around_message,
        context_messages=context_messages,
        limit=limit,
    )
    messages = []
    for index in range(window.start, window.end):
        message = records[index]
        if not isinstance(message, dict):
            return {
                "error": "invalid_message_record",
                "session_id": session_id,
                "message_index": index,
            }
        if not visible(message):
            messages.append({"message_index": index, "redacted": True})
            continue
        text = archive_text(message.get("content"))
        row = {
            "message_index": index,
            "role": _label(message.get("role"), 32),
            "content": text[:_MAX_TEXT],
            "content_truncated": len(text) > _MAX_TEXT,
        }
        if include_metadata:
            row.update(
                id=_label(message.get("id")),
                category=_label(message.get("category"), 64),
                tool_call_id=_label(message.get("tool_call_id")),
                timestamp=_label(message.get("timestamp")),
            )
        messages.append(row)
    result = {
        "session_id": path.stem,
        "agent_id": agent,
        "total_messages": len(records),
        "message_start": window.start,
        "next_message_start": window.end,
        "messages": messages,
    }
    if include_metadata:
        result.update(_session_details(agent, path, data))
        result["last_active"] = _label(data.get("last_active"))
    return result
