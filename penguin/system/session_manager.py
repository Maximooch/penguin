"""
Session management for Penguin conversation system.

This module handles session lifecycle operations including:
- Creating and loading sessions
- Saving sessions with transaction safety
- Managing session boundaries and transitions
- Creating continuation sessions for long-running conversations
"""

from __future__ import annotations

import json
import logging
import os
import threading
import weakref
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from penguin.config import CONVERSATIONS_PATH
from penguin.constants import DEFAULT_MAX_MESSAGES_PER_SESSION
from penguin.system.atomic_storage import (
    atomic_write_text,
    interprocess_lock,
    store_lock,
    synchronized_store,
)
from penguin.system.session_paths import (
    is_session_id,
    session_path,
    validate_session_id,
)
from penguin.system.session_preferences import preference_path, read_preferences
from penguin.system.state import MessageCategory, Session, create_message

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

__all__ = ["SessionManager", "SessionRead"]


@dataclass(frozen=True)
class SessionRead:
    """What was available under the requested ID, before any recovery writes."""

    status: Literal["loaded", "backup", "missing", "corrupt"]
    session: Session | None = None


class SessionManager:
    """
    Manages conversation sessions including creation, persistence, and boundaries.

    Handles session lifecycle operations such as:
    - Creating and loading sessions from storage
    - Saving sessions with transaction safety
    - Detecting when to create a new session
    - Creating continuation sessions for long-running conversations
    - Maintaining a lightweight index of all sessions
    """

    def __init__(
        self,
        base_path: str = CONVERSATIONS_PATH,
        max_messages_per_session: int = DEFAULT_MAX_MESSAGES_PER_SESSION,
        max_sessions_in_memory: int = 20,
        format: str = "json",
        auto_save_interval: int = 60,  # seconds
    ):
        """
        Initialize the session manager.

        Args:
            base_path: Directory for storing session files
            max_messages_per_session: Maximum messages before creating a new session
            max_sessions_in_memory: Maximum number of sessions to keep in memory
            format: File format for session storage (json only for now)
            auto_save_interval: Seconds between auto-saves of modified sessions
        """
        self.base_path = Path(base_path)
        self._store_lock = store_lock(self.base_path)
        self._index_locked = False
        # Counts modifications per session so a save can tell whether the
        # session changed while it was being serialised.
        self._dirty_lock = threading.Lock()
        self._revisions: dict[str, int] = {}
        # A request may outlive its LRU entry. Weak references distinguish an
        # eviction (still writable) from an explicit replacement or deletion
        # without retaining the transcript or one tombstone per past session.
        self._live_sessions: weakref.WeakValueDictionary[str, Session] = (
            weakref.WeakValueDictionary()
        )
        self._retired_sessions: weakref.WeakValueDictionary[int, Session] = (
            weakref.WeakValueDictionary()
        )
        self._saved_index: dict[str, dict[str, Any]] | None = None
        self._last_index_stat: tuple[int, int, int] | None = None
        self._async_save_lock = threading.Lock()
        self._pending_async_saves: dict[str, Session] = {}
        self._async_save_timer: threading.Timer | None = None
        self.max_messages_per_session = max_messages_per_session
        self.max_sessions_in_memory = max_sessions_in_memory
        self.format = format
        self.current_session: Session | None = None

        # Use OrderedDict as an LRU cache for sessions
        self.sessions: OrderedDict[str, tuple[Session, bool]] = (
            OrderedDict()
        )  # (session, is_modified)

        # Create directory if it doesn't exist
        os.makedirs(self.base_path, exist_ok=True)

        # Initialize the session index
        self.index_path = self.base_path / "session_index.json"
        self.session_index = self._load_or_create_index()
        self._saved_index = deepcopy(self.session_index)

        # Setup auto-save thread if interval > 0
        self.auto_save_interval = auto_save_interval
        if auto_save_interval > 0:
            self._stop_auto_save = threading.Event()
            stop = self._stop_auto_save
            self._auto_save_thread = threading.Thread(
                target=self._auto_save_loop,
                args=(
                    weakref.ref(self, lambda _: stop.set()),
                    stop,
                    auto_save_interval,
                ),
                daemon=True,
            )
            self._auto_save_thread.start()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Serialize file and index changes, including nested saves, across owners."""
        with self._store_lock:
            if self._index_locked:
                yield
                return
            with interprocess_lock(self.index_path.with_suffix(".json.lock")):
                self._index_locked = True
                try:
                    yield
                finally:
                    self._index_locked = False

    @synchronized_store
    def _load_or_create_index(self) -> dict[str, dict[str, Any]]:
        """Reconcile file stats, reading JSON only for missing or changed rows."""
        with self.transaction():
            if self.index_path.is_symlink():
                raise ValueError("Unsafe session index")
            previous = None
            stat = self._read_index_stat()
            if stat is not None:
                try:
                    with open(self.index_path, encoding="utf-8") as source:
                        previous = json.load(source)
                except (ValueError, RecursionError):
                    logger.warning("Rebuilding unreadable session index", exc_info=True)
            index = self._repair_index(
                previous if isinstance(previous, dict) else {}, stat[1] if stat else 0
            )
            if previous != index:
                try:
                    atomic_write_text(
                        self.index_path, json.dumps(index, separators=(",", ":"))
                    )
                except OSError:
                    # A read-only store may still have the last good backup.
                    logger.warning(
                        "Could not checkpoint repaired session index", exc_info=True
                    )
            # Capture the stamp under the same lock as the snapshot, so a peer
            # writing just after this read cannot trick the next fast-path save.
            self._last_index_stat = self._read_index_stat()
            return index

    def _repair_index(
        self, previous: dict[str, Any], index_mtime: int
    ) -> dict[str, dict[str, Any]]:
        """Drop deleted rows and cheaply migrate unchanged legacy index entries."""
        index: dict[str, dict[str, Any]] = {}
        suffix = f".{self.format}"
        with os.scandir(self.base_path) as files:
            for file in files:
                if not file.name.endswith(suffix) or not file.is_file(
                    follow_symlinks=False
                ):
                    continue
                sid = file.name.removesuffix(suffix)
                if not is_session_id(sid):
                    continue
                try:
                    stat = file.stat(follow_symlinks=False)
                    stamp = [stat.st_mtime_ns, stat.st_size]
                    old = previous.get(sid)
                    if isinstance(old, dict) and "last_active" in old:
                        if old.get("_file_stat") == stamp:
                            index[sid] = old
                            continue
                        if "_file_stat" not in old and stat.st_mtime_ns <= index_mtime:
                            index[sid] = {**old, "_file_stat": stamp}
                            continue
                    with open(
                        session_path(self.base_path, sid, self.format), encoding="utf-8"
                    ) as source:
                        data = json.load(source)
                    if not isinstance(data, dict) or data.get("id") != sid:
                        raise ValueError("Session ID does not match filename")
                    metadata = data.get("metadata", {})
                    if not isinstance(metadata, dict):
                        raise ValueError("Invalid session metadata")
                    index[sid] = self._index_entry(
                        sid,
                        data.get("created_at", ""),
                        data.get("last_active", ""),
                        metadata,
                        len(data.get("messages", [])),
                        stamp,
                    )
                except (OSError, ValueError, TypeError, RecursionError):
                    logger.warning("Unable to index session %s", sid, exc_info=True)
        return index

    def _index_entry(
        self,
        session_id: str,
        created_at: str,
        last_active: str,
        metadata: dict[str, Any],
        message_count: int,
        stamp: list[int],
    ) -> dict[str, Any]:
        """Build the same lightweight index row on save and crash recovery."""
        entry = {
            "created_at": created_at,
            "last_active": last_active,
            "message_count": message_count,
            "token_count": metadata.get("token_count", 0),
            "title": metadata.get("title", f"Session {session_id[-8:]}"),
            "_file_stat": stamp,
        }
        self._copy_metadata_to_index_entry(metadata, entry)
        if "continued_from" in metadata:
            source_tokens = metadata.get("source_session_tokens", 0)
            entry["continued_from"] = metadata["continued_from"]
            entry["source_session_tokens"] = source_tokens
            entry["total_chain_tokens"] = entry["token_count"] + source_tokens
        if "continued_to" in metadata:
            entry["continued_to"] = metadata["continued_to"]
        return entry

    def _read_index_stat(self) -> tuple[int, int, int] | None:
        try:
            st = self.index_path.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @synchronized_store
    def _save_index(self, index: dict[str, dict[str, Any]]) -> bool:
        """Atomically persist local index changes without erasing peer saves."""
        try:
            # Read, merge and write as one step across processes too, so a
            # peer's save between our read and our write is not overwritten.
            with self.transaction():
                if self.index_path.is_symlink():
                    raise ValueError("Unsafe session index")
                disk_stat = self._read_index_stat()
                unchanged_on_disk = (
                    self._saved_index is not None
                    and self._last_index_stat is not None
                    and disk_stat == self._last_index_stat
                )
                if unchanged_on_disk:
                    # No peer replaced our last snapshot. Avoid parsing the
                    # full index and only deep-copy modified entries.
                    atomic_write_text(
                        self.index_path,
                        json.dumps(index, separators=(",", ":")),
                    )
                    self._last_index_stat = self._read_index_stat()
                    assert self._saved_index is not None
                    for stale_key in list(self._saved_index.keys() - index.keys()):
                        self._saved_index.pop(stale_key, None)
                    for key, value in index.items():
                        if (
                            key not in self._saved_index
                            or value != self._saved_index[key]
                        ):
                            self._saved_index[key] = deepcopy(value)
                    return True

                merged: dict[str, dict[str, Any]] | None = None
                if self._saved_index is not None:
                    try:
                        with open(self.index_path, encoding="utf-8") as source:
                            on_disk = json.load(source)
                    except (FileNotFoundError, json.JSONDecodeError, UnicodeError):
                        on_disk = None
                    if isinstance(on_disk, dict):
                        merged = {
                            sid: entry
                            for sid, entry in on_disk.items()
                            if is_session_id(sid) and isinstance(entry, dict)
                        }
                        for key in self._saved_index.keys() - index.keys():
                            merged.pop(key, None)
                        for key, value in index.items():
                            if (
                                key not in self._saved_index
                                or value != self._saved_index[key]
                            ):
                                merged[key] = deepcopy(value)
                if merged is None:
                    merged = deepcopy(index)
                atomic_write_text(
                    self.index_path,
                    json.dumps(merged, separators=(",", ":")),
                )
                self._last_index_stat = self._read_index_stat()
            index.clear()
            index.update(merged)
            self._saved_index = deepcopy(merged)
            return True
        except (OSError, ValueError, TypeError) as error:
            logger.error("Error saving session index: %s", error)
            return False

    def _copy_metadata_to_index_entry(
        self,
        metadata: dict[str, Any],
        entry: dict[str, Any],
    ) -> None:
        """Copy lightweight session metadata needed by list views into the index."""
        for key in (
            "directory",
            "title_source",
            "agent_mode",
            "parentID",
            "parent_id",
            "parent_agent_id",
            "agent_id",
            "_opencode_agent_mode_v1",
            "_opencode_model_id_v1",
            "_opencode_provider_id_v1",
            "_opencode_variant_v1",
            "_penguin_title_source_v1",
            "providerID",
            "modelID",
            "variant",
        ):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                entry[key] = value.strip()
        goal = metadata.get("_penguin_goal_v1")
        if isinstance(goal, dict):
            indexed_goal = deepcopy(goal)
            indexed_goal["metadata"] = {}
            last_result = indexed_goal.get("last_result")
            if isinstance(last_result, dict):
                indexed_goal["last_result"] = {
                    key: deepcopy(last_result[key])
                    for key in (
                        "status",
                        "completion_type",
                        "finish_status",
                        "iterations",
                        "execution_time",
                        "usage",
                        "action_count",
                    )
                    if key in last_result
                }
            entry["_penguin_goal_v1"] = indexed_goal
        else:
            entry.pop("_penguin_goal_v1", None)

    @staticmethod
    def _auto_save_loop(
        owner: weakref.ReferenceType[SessionManager],
        stop: threading.Event,
        interval: int,
    ) -> None:
        """Do not keep an otherwise unreachable store alive while waiting."""
        while not stop.wait(interval):
            manager = owner()
            if manager is None:
                return
            try:
                manager._auto_save_sessions()
            except (OSError, ValueError, TypeError):
                logger.exception("Error in auto-save loop")
            finally:
                del manager

    @synchronized_store
    def _auto_save_sessions(self) -> None:
        """Persist dirty objects, leaving edits made during each save dirty."""
        with self._dirty_lock:
            pending = [session for session, dirty in self.sessions.values() if dirty]
        for session in pending:
            self.save_session(session)

    @synchronized_store
    def create_session(self) -> Session:
        """
        Create a new empty session.

        Returns:
            New Session object
        """
        session = Session()
        if not self.save_session(session):
            raise OSError("Could not create session")
        # The caller finishes initializing agent and other metadata after
        # creation. Keep the new session dirty until that metadata is flushed.
        self._add_to_session_cache(session.id, session)
        self.sessions[session.id] = (session, True)
        self.current_session = session

        logger.debug(f"Created new session: {session.id}")
        return session

    @synchronized_store
    def read_session(self, session_id: str, *, refresh: bool = False) -> SessionRead:
        """Read a specific ID without creating anything or changing the active turn.

        A refresh bypasses a clean read cache for cross-process transfers. An
        unsaved local edit always wins over its older on-disk snapshot.
        """
        validate_session_id(session_id)
        cached = self.sessions.get(session_id)
        if cached and (cached[1] or not refresh):
            return SessionRead("loaded", cached[0])
        found = False
        for backup in (False, True):
            path = session_path(self.base_path, session_id, self.format, backup=backup)
            if not path.exists():
                continue
            found = True
            try:
                with open(path, encoding="utf-8") as source:
                    data = json.load(source)
                if not isinstance(data, dict) or data.get("id") != session_id:
                    raise ValueError("Session ID does not match filename")
                session = Session.from_dict(data)
                if not isinstance(session.metadata, dict) or not session.validate():
                    raise ValueError("Invalid persisted session")
                session.metadata.setdefault("message_count", len(session.messages))
                return SessionRead("backup" if backup else "loaded", session)
            except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                logger.warning("Cannot read session %s", session_id, exc_info=True)
        return SessionRead("corrupt" if found else "missing")

    @synchronized_store
    def load_session(
        self, session_id: str, *, require_existing_session: bool = False
    ) -> Session | None:
        """Activate the exact session or return a separate recovery notice."""
        if require_existing_session and not any(
            session_path(
                self.base_path, session_id, self.format, backup=backup
            ).is_file()
            for backup in (False, True)
        ):
            return None
        result = self.read_session(session_id, refresh=require_existing_session)
        if result.status == "missing":
            return None
        if result.status == "corrupt":
            if require_existing_session:
                return None
            return self._create_recovery_session(session_id)
        if result.status == "backup":
            # Never clobber a primary fixed by a peer between read and repair.
            with self.transaction():
                result = self.read_session(session_id, refresh=True)
                if result.status == "backup":
                    try:
                        primary = session_path(self.base_path, session_id, self.format)
                        backup = session_path(
                            self.base_path, session_id, self.format, backup=True
                        )
                        atomic_write_text(primary, backup.read_text(encoding="utf-8"))
                    except OSError:
                        logger.warning(
                            "Could not repair session %s from backup",
                            session_id,
                            exc_info=True,
                        )
        if result.session is None:
            return None
        if (
            session_id not in self.sessions
            or self.sessions[session_id][0] is not result.session
        ):
            self._add_to_session_cache(session_id, result.session)
        self.sessions.move_to_end(session_id)
        self.current_session = result.session
        return result.session

    def _bind_session(self, session_id: str, session: Session | None) -> None:
        """Change the owner of an ID while holding the dirty-state lock."""
        previous = self._live_sessions.get(session_id)
        if previous is session:
            return
        if previous is not None:
            self._retired_sessions[id(previous)] = previous
        if session is None:
            self._live_sessions.pop(session_id, None)
        else:
            self._retired_sessions.pop(id(session), None)
            self._live_sessions[session_id] = session

    def session_for_request(self, session: Session) -> Session:
        """Bind a new conversation view without switching the current session."""
        with self._dirty_lock:
            return self._live_sessions.get(session.id, session)

    def require_writable_session(self, session: Session) -> None:
        """Reject a request still holding a replaced or deleted object."""
        with self._dirty_lock:
            if self._retired_sessions.get(id(session)) is session:
                raise ValueError("Session has been replaced or deleted")

    @synchronized_store
    def _add_to_session_cache(self, session_id: str, session: Session) -> None:
        """Add a session to the cache, managing the LRU behavior."""
        # Add to sessions cache
        with self._dirty_lock:
            self._bind_session(session_id, session)
            self.sessions[session_id] = (session, False)  # False = not modified

        # If we've exceeded max_sessions_in_memory, evict the least recently
        # used session that is saved. A session whose save fails stays in
        # memory (the cache briefly exceeds its limit) so its changes survive.
        if len(self.sessions) > self.max_sessions_in_memory:
            for candidate_id, (candidate, is_modified) in list(self.sessions.items()):
                if candidate_id == session_id:
                    continue
                if is_modified and (
                    self.save_session(candidate) is False
                    or self.sessions.get(candidate_id, (None, True))[1]
                ):
                    logger.warning(
                        "Keeping session %s in memory: it has unsaved changes",
                        candidate_id,
                    )
                    continue
                self.sessions.pop(candidate_id, None)
                with self._dirty_lock:
                    self._revisions.pop(candidate_id, None)
                logger.debug(f"Evicted session {candidate_id} from cache (LRU policy)")
                break

    @synchronized_store
    def _create_recovery_session(self, failed_session_id: str) -> Session:
        """
        Create a recovery session when loading fails.

        Args:
            failed_session_id: ID of the session that failed to load

        Returns:
            New Session object with recovery notice
        """
        # Extract original ID if possible, otherwise use as is
        if failed_session_id.startswith("session_"):
            original_id = failed_session_id
        else:
            original_id = f"session_{failed_session_id}"

        # Create new session with recovery notice
        session = Session(
            id=f"recovery_{Session().id}",
            metadata={
                "recovered_from": original_id,
                "recovery_time": datetime.now().isoformat(),
                "message_count": 1,
            },
        )

        # Add recovery notice message
        recovery_message = create_message(
            role="system",
            content=(
                f"This is a recovery session. The original session '{original_id}' "
                "could not be loaded due to file corruption or other errors."
            ),
            category=MessageCategory.SYSTEM,
            metadata={"type": "recovery_notice"},
        )
        session.add_message(recovery_message)

        # Persist the notice under its own ID. Never overwrite the two
        # original files or publish an index entry with no backing file.
        session.metadata["title"] = f"Recovery of {original_id[-8:]}"
        if not self.save_session(session):
            raise OSError("Could not save session recovery notice")
        self._add_to_session_cache(session.id, session)

        logger.info(
            f"Created recovery session {session.id} for failed session {original_id}"
        )

        return session

    @synchronized_store
    def save_session(self, session: Session | None = None) -> bool:
        """
        Save a session with transaction safety.

        Args:
            session: Session to save (defaults to current_session)

        Returns:
            True if saved successfully, False otherwise
        """
        session = session or self.current_session
        if not session:
            logger.error("No session to save")
            return False

        validate_session_id(session.id)
        try:
            self.require_writable_session(session)
            backup_path = session_path(
                self.base_path, session.id, self.format, backup=True
            )
            target_path = session_path(self.base_path, session.id, self.format)

            # Update session metadata
            session.metadata["message_count"] = len(session.messages)
            session.last_active = datetime.now().isoformat()

            token_count = session.total_tokens
            session.metadata["token_count"] = token_count

            # Serialize before touching disk; preserve a complete previous version.
            with self._dirty_lock:
                saved_revision = self._revisions.get(session.id, 0)
            serialized = session.to_json()
            with self.transaction():
                if target_path.exists():
                    atomic_write_text(
                        backup_path, target_path.read_text(encoding="utf-8")
                    )
                atomic_write_text(target_path, serialized)
                stat = target_path.stat()
                self.session_index[session.id] = self._index_entry(
                    session.id,
                    session.created_at,
                    session.last_active,
                    session.metadata,
                    session.metadata["message_count"],
                    [stat.st_mtime_ns, stat.st_size],
                )
                if self._save_index(self.session_index) is False:
                    if self.sessions.get(session.id, (None,))[0] is session:
                        self.sessions[session.id] = (session, True)
                    return False

            # Clean only if nothing changed since the snapshot was taken.
            with self._dirty_lock:
                self._bind_session(session.id, session)
                still_modified = self._revisions.get(session.id, 0) != saved_revision
                if session.id in self.sessions:
                    self.sessions[session.id] = (session, still_modified)
            with self._async_save_lock:
                if not still_modified:
                    self._pending_async_saves.pop(session.id, None)

            logger.debug(f"Saved session {session.id} with {token_count} tokens")
            return True

        except (OSError, ValueError, TypeError, RecursionError) as e:
            logger.error(f"Error saving session {session.id}: {e!s}")
            if self.sessions.get(session.id, (None,))[0] is session:
                self.sessions[session.id] = (session, True)
            return False

    @synchronized_store
    def check_session_boundary(self, session: Session | None = None) -> bool:
        """
        Check if a session has reached its boundary and should transition.

        Args:
            session: Session to check (defaults to current_session)

        Returns:
            True if session should transition, False otherwise
        """
        session = session or self.current_session
        if not session:
            return False

        # Simple boundary check based on total message count only
        # Token budget concerns are handled by ContextWindowManager
        return len(session.messages) >= self.max_messages_per_session

    @synchronized_store
    def create_continuation_session(
        self, source_session: Session | None = None
    ) -> Session:
        """
        Continue a session that reached its message limit.

        The continuation keeps the source session's id, so clients that
        address the conversation by id (TUI, web, ACP) keep working. It
        carries the SYSTEM and CONTEXT messages, a transition marker and the
        most recent history. The full history up to this point is archived
        under a new id; the continuation's ``continued_from`` points at the
        archive and the archive's ``continued_to`` points back.

        Args:
            source_session: Session to continue. Defaults to the current session.

        Returns:
            The continuation Session (same id as the source)
        """
        source_session = source_session or self.current_session
        if not source_session:
            raise ValueError("No source session provided for continuation")

        live_id = validate_session_id(source_session.id)
        self.require_writable_session(source_session)
        source_token_count = source_session.total_tokens
        now = datetime.now().isoformat()

        # Archive: everything so far, under a new id.
        archive = Session(
            messages=list(source_session.messages),
            created_at=source_session.created_at,
            last_active=source_session.last_active,
            metadata={
                **source_session.metadata,
                "token_count": source_token_count,
                "message_count": len(source_session.messages),
                "continued_to": live_id,
                "continuation_time": now,
                "archived_from": live_id,
            },
            llm_request_lifecycles=list(source_session.llm_request_lifecycles),
            tool_call_records=list(source_session.tool_call_records),
            tool_result_records=list(source_session.tool_result_records),
        )

        carried_metadata = {
            key: value
            for key, value in source_session.metadata.items()
            if key not in {"continued_to", "continuation_time", "archived_from"}
        }
        continuation = Session(
            id=live_id,
            created_at=source_session.created_at,
            metadata={
                **carried_metadata,
                "continued_from": archive.id,
                "original_created_at": source_session.metadata.get(
                    "original_created_at", source_session.created_at
                ),
                "continuation_index": int(
                    source_session.metadata.get("continuation_index", 0) or 0
                )
                + 1,
                "source_session_tokens": source_token_count,
            },
        )

        # SYSTEM and CONTEXT carry over in full, except earlier markers.
        pinned = [
            msg
            for msg in source_session.messages
            if msg.category in (MessageCategory.SYSTEM, MessageCategory.CONTEXT)
            and (msg.metadata or {}).get("type") != "session_transition"
        ]
        for msg in pinned:
            continuation.add_message(msg)
        continuation.add_message(
            create_message(
                role="system",
                content=(
                    f"Continuing session {live_id}; earlier history is "
                    f"archived as {archive.id}."
                ),
                category=MessageCategory.SYSTEM,
                metadata={
                    "type": "session_transition",
                    "previous_session": archive.id,
                    "previous_session_tokens": source_token_count,
                },
            )
        )

        # Recent history, oldest first, starting at a user message so the
        # carried part does not open on a tool result without its call.
        history = [
            msg
            for msg in source_session.messages
            if msg.category not in (MessageCategory.SYSTEM, MessageCategory.CONTEXT)
        ]
        room = self.max_messages_per_session - len(continuation.messages) - 1
        carry = max(0, min(room, max(2, self.max_messages_per_session // 10)))
        start = max(0, len(history) - carry)
        for index in range(start, len(history)):
            msg = history[index]
            if msg.role == "user" and msg.category == MessageCategory.DIALOG:
                start = index
                break
        else:
            # No user message in the window (a long tool run). A tool result
            # must follow its call: walk back to the assistant message that
            # made it, or, with no room left, skip the orphaned results.
            while (
                0 < start < len(history)
                and history[start].role == "tool"
                and len(history) - start < room
            ):
                start -= 1
            while start < len(history) and history[start].role == "tool":
                start += 1
        tail = history[start:]
        for msg in tail:
            continuation.add_message(msg)
        carried_calls = {
            str((msg.metadata or {}).get("tool_call_id") or "") for msg in tail
        } - {""}
        for name in ("tool_call_records", "tool_result_records"):
            setattr(
                continuation,
                name,
                [
                    record
                    for record in getattr(source_session, name)
                    if isinstance(record, dict)
                    and str(record.get("call_id") or "") in carried_calls
                ],
            )
        continuation.metadata["message_count"] = len(continuation.messages)
        continuation.metadata["token_count"] = continuation.total_tokens

        live_title = self.session_index.get(live_id, {}).get(
            "title", f"Session {live_id[-8:]}"
        )
        part = continuation.metadata["continuation_index"]
        archive.metadata["title"] = f"{live_title} (archived part {part})"
        with self.transaction():
            if not self.save_session(archive):
                raise OSError(f"Could not archive session {live_id}; not continuing")
            if not self.save_session(continuation):
                # On an index-only failure the primary may already be new. Keep
                # the full source dirty so an ordinary save can restore it.
                self.sessions[live_id] = (source_session, True)
                self.current_session = source_session
                raise OSError(f"Could not save continuation for {live_id}")
            self.sessions[live_id] = (continuation, False)
            self.sessions.move_to_end(live_id)
            self.current_session = continuation

        logger.info(
            f"Continued session {live_id}: archived {len(archive.messages)} messages "
            f"as {archive.id}, carried {len(tail)} recent messages"
        )
        return continuation

    @synchronized_store
    def list_sessions(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """List recent sessions using the index, hiding internal stat stamps."""
        ranked = sorted(
            self.session_index.items(),
            key=lambda pair: pair[1].get("last_active", ""),
            reverse=True,
        )
        result = []
        for session_id, metadata in ranked[offset : offset + limit]:
            if not is_session_id(session_id):
                continue
            row = {**metadata, "id": session_id}
            row.pop("_file_stat", None)
            if not row.get("title"):
                row["title"] = self._session_title(session_id)
            result.append(row)
        return result

    def _session_title(self, session_id: str) -> str:
        """Recover a legacy missing title from the first user text block."""
        session = self.read_session(session_id).session
        if session is not None:
            for message in session.messages:
                if message.role != "user":
                    continue
                text = message.content
                if isinstance(text, list):
                    text = next(
                        (
                            part.get("text")
                            for part in text
                            if isinstance(part, dict) and part.get("type") == "text"
                        ),
                        None,
                    )
                if isinstance(text, str) and text:
                    line = text.split("\n", 1)[0]
                    return line if len(line) <= 40 else line[:37] + "..."
        return f"Session {session_id[-8:]}"

    @synchronized_store
    def delete_session(self, session_id: str) -> bool:
        """
        Delete a session and its files.

        Args:
            session_id: ID of the session to delete

        Returns:
            True if deleted successfully, False otherwise
        """
        validate_session_id(session_id)
        try:
            with self.transaction():
                primary = session_path(self.base_path, session_id, self.format)
                backup = session_path(
                    self.base_path, session_id, self.format, backup=True
                )
                prompt_file = preference_path(self.base_path, session_id)
                previous = read_preferences(prompt_file)
                if self._read_index_stat() != self._last_index_stat:
                    self.session_index = self._load_or_create_index()
                    self._saved_index = deepcopy(self.session_index)
                row = self.session_index.pop(session_id, None)
                if row is not None and not self._save_index(self.session_index):
                    self.session_index[session_id] = row
                    return False
                try:
                    # Keep the authoritative file until every other delete worked.
                    primary.with_name(primary.name + ".temp").unlink(missing_ok=True)
                    backup.unlink(missing_ok=True)
                    prompt_file.unlink(missing_ok=True)
                    primary.unlink(missing_ok=True)
                except OSError:
                    if row is not None:
                        self.session_index[session_id] = row
                        self._save_index(self.session_index)
                    if previous is not None and not prompt_file.exists():
                        atomic_write_text(prompt_file, previous)
                    raise
                with self._dirty_lock:
                    self._bind_session(session_id, None)
                    self.sessions.pop(session_id, None)
                    self._revisions.pop(session_id, None)
                with self._async_save_lock:
                    self._pending_async_saves.pop(session_id, None)
                if self.current_session and self.current_session.id == session_id:
                    self.current_session = None
                return True
        except (OSError, ValueError):
            logger.exception("Error deleting session %s", session_id)
            return False

    @synchronized_store
    def adopt_current_session(self, session: Session) -> bool:
        """Make ``session`` the current session and the only cached copy of its id.

        Used after a rollback or branch, where a restored object replaces a live
        one that may share its id. The stale object is dropped from the cache so
        a later auto-save cannot write its history back.

        Args:
            session: The restored or branched session.

        Returns:
            True if the session was saved, False otherwise.
        """
        validate_session_id(session.id)
        self.current_session = session
        self._add_to_session_cache(session.id, session)
        self.mark_session_modified(session.id)
        return self.save_session(session)

    def track_modified_session(self, session: Session) -> None:
        """Retain the supplied object even if a different session is current."""
        self.mark_session_modified(session.id, session=session)

    def mark_session_modified(
        self, session_id: str, *, session: Session | None = None
    ) -> None:
        """Track a changed object, including one evicted from the LRU cache.

        An unknown ID alone cannot identify the object holding the edits. Raise
        instead of silently recording a revision that no writer can persist.
        """
        validate_session_id(session_id)
        if session is not None and session.id != session_id:
            raise ValueError("Modified session ID mismatch")
        with self._dirty_lock:
            if (
                session is not None
                and self._retired_sessions.get(id(session)) is session
            ):
                raise ValueError("Session has been replaced or deleted")
            if session_id in self.sessions:
                cached, _ = self.sessions[session_id]
                if session is not None and cached is not session:
                    raise ValueError("Modified session has already been replaced")
                self._revisions[session_id] = self._revisions.get(session_id, 0) + 1
                self.sessions[session_id] = (cached, True)
                return
        with self._store_lock:
            target = session or self.current_session
            if target is None or target.id != session_id:
                raise KeyError("No session object for modified session")
            self.require_writable_session(target)
            if session_id not in self.sessions:
                self._add_to_session_cache(session_id, target)
            self.mark_session_modified(session_id, session=target)

    @synchronized_store
    def request_save(
        self,
        session: Session | None = None,
        *,
        debounce_seconds: float = 0.5,
    ) -> bool:
        """Schedule a coalesced background save so hot tool loops never block.

        Multiple rapid calls within ``debounce_seconds`` coalesce into one
        atomic background ``save_session`` call. Explicit callers needing
        immediate durability on disk should call ``save_session`` or
        ``flush_pending_saves``.
        """
        target = session or self.current_session
        if target is None:
            return False
        self.mark_session_modified(target.id, session=target)
        delay = max(0.01, float(debounce_seconds))
        with self._async_save_lock:
            self._pending_async_saves[target.id] = target
            if self._async_save_timer is None or not self._async_save_timer.is_alive():
                timer = threading.Timer(delay, self.flush_pending_saves)
                timer.daemon = True
                self._async_save_timer = timer
                timer.start()
        return True

    @synchronized_store
    def flush_pending_saves(self) -> int:
        """Synchronously flush all coalesced background save requests."""
        with self._async_save_lock:
            timer = self._async_save_timer
            self._async_save_timer = None
            pending = list(self._pending_async_saves.values())
            self._pending_async_saves.clear()
        if timer is not None and timer is not threading.current_thread():
            timer.cancel()
        flushed = 0
        for session in pending:
            try:
                if self.save_session(session):
                    flushed += 1
            except (ValueError, OSError) as exc:
                logger.warning(
                    "Deferred session save failed for %s: %s", session.id, exc
                )
        return flushed

    def close(self) -> None:
        """Stop automatic saves and flush edits at explicit runtime shutdown."""
        if self.auto_save_interval > 0:
            self._stop_auto_save.set()
            if self._auto_save_thread is not threading.current_thread():
                self._auto_save_thread.join()
        self.flush_pending_saves()
        self._auto_save_sessions()
        if any(dirty for _, dirty in self.sessions.values()):
            raise OSError("Some sessions could not be saved during shutdown")
