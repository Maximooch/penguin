"""Session-store lookup helpers shared by core and web services."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from penguin.system.session_paths import is_session_id, session_path

SessionLoader = Callable[[Any, str], Any | None]

logger = logging.getLogger(__name__)

__all__ = [
    "SessionLoader",
    "close_session_stores",
    "file_session_ids",
    "find_session_store",
    "iter_session_managers",
    "load_without_switching",
    "session_file_exists",
]


def load_without_switching(manager: Any, session_id: str) -> Any | None:
    """Read a session for inspection or delivery without activating it."""
    # Mutable goal and gateway sessions must participate in the store's LRU
    # and revision tracking. A detached read_session snapshot does neither.
    with getattr(manager, "_store_lock", nullcontext()):
        previous = getattr(manager, "current_session", None)
        try:
            loader = getattr(manager, "load_session", None)
            session = loader(session_id) if callable(loader) else None
            if session is None or str(getattr(session, "id", "")) != session_id:
                return None
            return session
        finally:
            if hasattr(manager, "current_session"):
                manager.current_session = previous


def iter_session_managers(conversation_manager: Any) -> list[Any]:
    """Return unique session manager instances across default and agent stores."""

    if conversation_manager is None:
        return []

    candidates: list[Any] = []
    default_manager = getattr(conversation_manager, "session_manager", None)
    if default_manager is not None:
        candidates.append(default_manager)

    agent_managers = getattr(conversation_manager, "agent_session_managers", {})
    if isinstance(agent_managers, dict):
        candidates.extend(agent_managers.values())

    unique: list[Any] = []
    seen: set[int] = set()
    for manager in candidates:
        manager_id = id(manager)
        if manager_id in seen:
            continue
        seen.add(manager_id)
        unique.append(manager)
    return unique


def close_session_stores(owner: Any) -> None:
    """Drain each distinct native session store once at runtime shutdown."""
    manager = getattr(owner, "conversation_manager", owner)
    for store in iter_session_managers(manager):
        close = getattr(store, "close", None)
        if callable(close):
            try:
                close()
            except OSError:
                logger.exception("Failed to flush a session store at shutdown")


def session_file_exists(manager: Any, session_id: str) -> bool:
    """Check the primary and backup directly, even when the index is stale."""
    root = getattr(manager, "base_path", None)
    file_format = getattr(manager, "format", "json")
    if not root or not is_session_id(session_id):
        return False
    try:
        return any(
            session_path(Path(root), session_id, file_format, backup=backup).is_file()
            for backup in (False, True)
        )
    except (OSError, TypeError, ValueError):
        return False


def find_session_store(
    owner: Any,
    session_id: str,
    *,
    load_session: SessionLoader | None = None,
) -> tuple[Any | None, Any | None]:
    """Locate a session and its owning session manager."""

    if not is_session_id(session_id):
        return None, None

    conversation_manager = getattr(owner, "conversation_manager", owner)
    for manager in iter_session_managers(conversation_manager):
        cached = getattr(manager, "sessions", {})
        if isinstance(cached, dict) and session_id in cached:
            cached_entry = cached[session_id]
            if isinstance(cached_entry, tuple) and cached_entry:
                return cached_entry[0], manager
            return cached_entry, manager

        loader = load_session or _default_load_session
        index = getattr(manager, "session_index", {})
        if (isinstance(index, dict) and session_id in index) or session_file_exists(
            manager, session_id
        ):
            session = loader(manager, session_id)
            if session is not None and getattr(session, "id", session_id) == session_id:
                return session, manager

    return None, None


def file_session_ids(manager: Any) -> list[str]:
    """Return session ids found on disk for a manager."""

    base_path = getattr(manager, "base_path", None)
    if not base_path:
        return []

    try:
        root = Path(base_path)
    except TypeError:
        return []
    if not root.exists() or not root.is_dir():
        return []

    session_format = getattr(manager, "format", "json")
    if not isinstance(session_format, str) or not session_format.strip():
        session_format = "json"

    suffix = f".{session_format}"
    with os.scandir(root) as files:
        return [
            file.name.removesuffix(suffix)
            for file in files
            if file.name.endswith(suffix)
            and is_session_id(file.name.removesuffix(suffix))
            and file.is_file(follow_symlinks=False)
        ]


def _default_load_session(manager: Any, session_id: str) -> Any | None:
    loader = getattr(manager, "load_session", None)
    if not callable(loader):
        return None
    try:
        return loader(session_id)
    except Exception:
        return None
