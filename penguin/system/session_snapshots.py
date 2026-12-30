"""Read and replace related native sessions under their stores' normal locks."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.system.atomic_storage import atomic_write_text
from penguin.system.session_manager import SessionManager
from penguin.system.session_paths import is_indirect_path, is_session_id, session_path
from penguin.system.session_preferences import preference_path, read_preferences

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from penguin.system.state import Session

__all__ = [
    "SessionCopies",
    "SnapshotConflict",
    "SnapshotLimit",
    "StoredSession",
    "locked_copies",
]

logger = logging.getLogger(__name__)


class SnapshotConflict(ValueError):
    """A session ID is ambiguous, corrupt or part of an incomplete graph."""


class SnapshotLimit(ValueError):
    """A session tree exceeds the supported transfer budget."""


@dataclass(frozen=True)
class StoredSession:
    """One snapshot and the manager that owns its primary and backup."""

    manager: SessionManager
    session: Session


def _indexed_metadata(manager: SessionManager) -> dict[str, dict[str, Any]]:
    """Include peer-created children and unsaved local changes without activation."""
    rows = manager.session_index.copy()
    if is_indirect_path(manager.index_path):
        raise SnapshotConflict("Unsafe index")
    if manager._read_index_stat() != manager._last_index_stat:
        try:
            disk = json.loads(manager.index_path.read_text(encoding="utf-8"))
            if isinstance(disk, dict):
                rows = {
                    sid: row
                    for sid, row in disk.items()
                    if is_session_id(sid) and isinstance(row, dict)
                }
        except (FileNotFoundError, ValueError, RecursionError):
            raise SnapshotConflict("Unreadable index") from None
    for sid, (session, dirty) in list(manager.sessions.items()):
        if dirty:
            rows[sid] = session.metadata
    return rows


class SessionCopies:
    """A locked view across the default and registered or archived agent stores."""

    def __init__(self, default: SessionManager, stores: list[SessionManager]) -> None:
        self.default = default
        self.stores = stores
        self.children: dict[str, set[str]] = defaultdict(set)
        for store in stores:
            for sid, row in _indexed_metadata(store).items():
                parent = row.get("parentID") or row.get("parent_id")
                if is_session_id(parent) and parent != sid:
                    self.children[parent].add(sid)

    def find(self, session_id: str) -> StoredSession | None:
        """Read the exact ID without accepting recovery IDs or a stale clean cache."""
        found = None
        for store in self.stores:
            read = store.read_session(session_id, refresh=True)
            if read.status == "corrupt":
                raise SnapshotConflict("Corrupt session")
            if read.session is not None:
                if found is not None:
                    raise SnapshotConflict("Ambiguous session ID")
                found = StoredSession(store, read.session)
        return found

    def tree(
        self, session_id: str, *, max_sessions: int, max_bytes: int
    ) -> dict[str, StoredSession]:
        """Collect descendants and native continuation archives exactly once."""
        result: dict[str, StoredSession] = {}
        pending = [session_id]
        content_bytes = 0
        while pending:
            sid = pending.pop()
            if sid in result:
                continue
            if len(result) >= max_sessions:
                raise SnapshotLimit("Too many sessions")
            stored = self.find(sid)
            if stored is None:
                if sid == session_id:
                    return {}
                raise SnapshotConflict("Missing child or archive")
            session = stored.session
            for message in session.messages:
                content_bytes += len(
                    json.dumps(
                        message.content, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                )
                if content_bytes > max_bytes:
                    raise SnapshotLimit("Too much content")
            result[sid] = stored
            pending.extend(sorted(self.children.get(sid, ())))
            archive = session.metadata.get("continued_from")
            if archive:
                if not is_session_id(archive):
                    raise SnapshotConflict("Invalid archive ID")
                pending.append(archive)
        return result

    def install(self, changes: list[StoredSession]) -> None:
        """Write children before the root and roll back reported I/O failures."""
        if not changes:
            return
        grouped: dict[SessionManager, list[Session]] = defaultdict(list)
        for item in changes:
            grouped[item.manager].append(item.session)
        with ExitStack() as stack:
            originals = {
                manager: stack.enter_context(_rollback_on_failure(manager, targets))
                for manager, targets in grouped.items()
            }
            for item in reversed(changes):
                if not item.manager.save_session(item.session):
                    raise OSError("Could not persist a session snapshot")
                # A transferred conversation never inherits local prompt selections.
                preference_path(item.manager.base_path, item.session.id).unlink(
                    missing_ok=True
                )
            # Existing ConversationSystem instances can retain references even
            # after LRU eviction. Update these only once every write succeeded.
            for item in changes:
                manager = item.manager
                new = item.session
                old = originals[manager].get(new.id)
                if old is not None:
                    vars(old).update(vars(new))
                    with manager._dirty_lock:
                        # A transfer refreshes existing references in place.
                        # The temporary write object must not own future turns.
                        manager._bind_session(new.id, old)
                        if new.id in manager.sessions:
                            manager.sessions[new.id] = (old, False)
                current = manager.current_session
                if current is not None and current.id == new.id:
                    vars(current).update(vars(new))


@contextmanager
def _rollback_on_failure(
    store: SessionManager, sessions: list[Session]
) -> Iterator[dict[str, Session]]:
    """Retain the files and small cache entries touched by a multi-session write."""
    paths = [store.index_path]
    preferences = {}
    cached = {}
    owners = {}
    for session in sessions:
        prompt_file = preference_path(store.base_path, session.id)
        preferences[prompt_file] = read_preferences(prompt_file)
        for backup in (False, True):
            paths.append(
                session_path(store.base_path, session.id, store.format, backup=backup)
            )
        if session.id in store.sessions:
            cached[session.id] = store.sessions[session.id]
        if (owner := store._live_sessions.get(session.id)) is not None:
            owners[session.id] = owner
    before = {
        path: path.read_text(encoding="utf-8") if path.exists() else None
        for path in paths
    }
    before.update(preferences)
    index = store.session_index.copy()
    baseline = store._saved_index.copy() if store._saved_index is not None else None
    pending = store._pending_async_saves.copy()
    completed = False
    try:
        yield owners
        completed = True
    finally:
        if not completed:
            store.session_index.clear()
            store.session_index.update(index)
            store._saved_index = baseline
            store._last_index_stat = None
            with store._dirty_lock:
                for session in sessions:
                    store._bind_session(session.id, owners.get(session.id))
                store.sessions.update(cached)
            store._pending_async_saves.update(pending)
            errors = []
            for path, text in reversed(before.items()):
                try:
                    if text is None:
                        path.unlink(missing_ok=True)
                    elif not path.exists() or path.read_text(encoding="utf-8") != text:
                        atomic_write_text(path, text)
                except OSError as exc:
                    errors.append(exc)
                    logger.exception("Could not roll back a session file")
            if errors:
                raise OSError("Session rollback was incomplete") from errors[0]


@contextmanager
def locked_copies(
    default: SessionManager, registered: list[SessionManager]
) -> Iterator[SessionCopies]:
    """Acquire a consistent lock order, including agent stores after a restart."""
    if is_indirect_path(default.base_path):
        raise SnapshotConflict("Invalid session store")
    root = default.base_path.resolve(strict=True)
    stores: dict[Path, SessionManager] = {root: default}
    for store in registered:
        if is_indirect_path(store.base_path):
            raise SnapshotConflict("Invalid agent store")
        target = store.base_path.resolve(strict=True)
        if not target.is_relative_to(root):
            raise SnapshotConflict("Agent store outside the conversations directory")
        stores.setdefault(target, store)
    # Never turn an imported agent name into a filesystem path. Discover only
    # actual session stores directly below the trusted conversations directory.
    for path in root.iterdir():
        if not is_session_id(path.name) or is_indirect_path(path) or not path.is_dir():
            continue
        resolved = path.resolve(strict=True)
        if resolved.parent != root or resolved in stores:
            continue
        index = resolved / "session_index.json"
        if not is_indirect_path(index) and index.is_file():
            stores[resolved] = SessionManager(str(resolved), auto_save_interval=0)

    with ExitStack() as stack:
        managers = [stores[path] for path in sorted(stores)]
        for manager in managers:
            stack.enter_context(manager.transaction())
        yield SessionCopies(default, managers)
