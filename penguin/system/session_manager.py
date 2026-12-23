"""
Session management for Penguin conversation system.

This module handles session lifecycle operations including:
- Creating and loading sessions
- Saving sessions with transaction safety
- Managing session boundaries and transitions
- Creating continuation sessions for long-running conversations
"""

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

# ------------------------------------------------------------------
# Ensure builtins.open is always available (some libraries may delete
# or monkey-patch it which breaks file operations).
# ------------------------------------------------------------------
import builtins  # noqa: E402
import io  # noqa: E402
if not hasattr(builtins, "open") or builtins.open is None:  # type: ignore[attr-defined]
    builtins.open = io.open  # type: ignore[attr-defined]

# ------------------------------------------------------------------
# Capture a stable reference to the open function to avoid issues if
# third-party libraries later delete or monkey-patch builtins.open.
# ------------------------------------------------------------------
_safe_open = builtins.open  # type: ignore[assignment]
# Ensure the builtins namespace retains a valid open function even if
# external libraries attempt to remove or overwrite it later.
builtins.open = _safe_open  # type: ignore[attr-defined]

from penguin.config import CONVERSATIONS_PATH
from penguin.system.state import Message, MessageCategory, Session, create_message
from penguin.system.atomic_storage import (
    atomic_write_text,
    interprocess_lock,
    store_lock,
    synchronized_store,
)
from penguin.constants import DEFAULT_MAX_MESSAGES_PER_SESSION


logger = logging.getLogger(__name__)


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
        auto_save_interval: int = 60  # seconds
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
        # Counts modifications per session so a save can tell whether the
        # session changed while it was being serialised.
        self._dirty_lock = threading.Lock()
        self._revisions: Dict[str, int] = {}
        self._saved_index: Optional[Dict[str, Dict[str, Any]]] = None
        self._last_index_stat: Optional[Tuple[int, int, int]] = None
        self._async_save_lock = threading.Lock()
        self._pending_async_saves: Dict[str, Session] = {}
        self._async_save_timer: Optional[threading.Timer] = None
        self.max_messages_per_session = max_messages_per_session
        self.max_sessions_in_memory = max_sessions_in_memory
        self.format = format
        self.current_session: Optional[Session] = None
        
        # Use OrderedDict as an LRU cache for sessions
        self.sessions: OrderedDict[str, Tuple[Session, bool]] = OrderedDict()  # (session, is_modified)
        
        # Create directory if it doesn't exist
        os.makedirs(self.base_path, exist_ok=True)
        
        # Initialize the session index
        self.index_path = self.base_path / "session_index.json"
        self.session_index = self._load_or_create_index()
        self._saved_index = deepcopy(self.session_index)
        self._last_index_stat = self._read_index_stat()
        
        # Setup auto-save thread if interval > 0
        self.auto_save_interval = auto_save_interval
        if auto_save_interval > 0:
            self._stop_auto_save = threading.Event()
            self._auto_save_thread = threading.Thread(
                target=self._auto_save_loop, 
                daemon=True
            )
            self._auto_save_thread.start()
    
    @synchronized_store
    def _load_or_create_index(self) -> Dict[str, Dict[str, Any]]:
        """Load the session index or create it if it doesn't exist."""
        if not self.index_path.exists():
            # Create an empty index
            index = {}
            self._save_index(index)
            return index
            
        try:
            with _safe_open(self.index_path, 'r', encoding='utf-8') as f:
                index = json.load(f)
            if not isinstance(index, dict) or self._session_index_is_stale(
                index
            ):
                return self._rebuild_index()
            return index
        except Exception as e:
            logger.error(f"Error loading session index: {str(e)}")
            # Create a new index by scanning the directory
            return self._rebuild_index()

    def _session_index_is_stale(self, index: Dict[str, Dict[str, Any]]) -> bool:
        """Return whether session files contain state newer than the index."""

        try:
            index_mtime = self.index_path.stat().st_mtime_ns
            session_paths = [
                path
                for path in self.base_path.glob(f"*.{self.format}")
                if path.name != f"session_index.{self.format}"
            ]
            session_ids = {path.stem for path in session_paths}
            if session_ids != set(index):
                return True
            return any(
                path.stat().st_mtime_ns > index_mtime for path in session_paths
            )
        except OSError:
            return True
    
    @synchronized_store
    def _rebuild_index(self) -> Dict[str, Dict[str, Any]]:
        """Rebuild the session index by scanning session files."""
        logger.info("Rebuilding session index from files")
        index = {}
        
        # Scan for session files
        for path in self.base_path.glob(f"*.{self.format}"):
            if path.name == f"session_index.{self.format}":
                continue
                
            session_id = path.stem
            try:
                # Load minimal metadata without loading all messages
                with _safe_open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    
                # Extract key metadata
                metadata = data.get("metadata", {})
                created_at = data.get("created_at", "")
                last_active = data.get("last_active", "")
                
                index[session_id] = {
                    "created_at": created_at,
                    "last_active": last_active,
                    "message_count": metadata.get("message_count", 0),
                    "title": metadata.get("title", f"Session {session_id[-8:]}")
                }
                self._copy_metadata_to_index_entry(metadata, index[session_id])
            except Exception as e:
                logger.error(f"Error reading session metadata from {path}: {str(e)}")
        
        # Save the rebuilt index
        self._save_index(index)
        return index
    
    def _read_index_stat(self) -> Optional[Tuple[int, int, int]]:
        try:
            st = self.index_path.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @synchronized_store
    def _save_index(self, index: Dict[str, Dict[str, Any]]) -> bool:
        """Atomically persist local index changes without erasing peer saves."""
        try:
            # Read, merge and write as one step across processes too, so a
            # peer's save between our read and our write is not overwritten.
            lock_path = self.index_path.with_name(self.index_path.name + ".lock")
            with interprocess_lock(lock_path):
                disk_stat = self._read_index_stat()
                unchanged_on_disk = (
                    self._saved_index is not None
                    and self._last_index_stat is not None
                    and disk_stat == self._last_index_stat
                )
                if unchanged_on_disk:
                    # Fast path: no peer process replaced session_index.json since our last
                    # atomic write (same inode + mtime_ns + size). Skip re-parsing the
                    # full index file and only deepcopy modified entries.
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

                merged: Optional[Dict[str, Dict[str, Any]]] = None
                if self._saved_index is not None:
                    try:
                        with _safe_open(
                            self.index_path, "r", encoding="utf-8"
                        ) as source:
                            on_disk = json.load(source)
                    except (FileNotFoundError, json.JSONDecodeError, UnicodeError):
                        on_disk = None
                    if isinstance(on_disk, dict):
                        merged = on_disk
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
        metadata: Dict[str, Any],
        entry: Dict[str, Any],
    ) -> None:
        """Copy lightweight session metadata needed by list views into the index."""
        for key in (
            "directory",
            "title_source",
            "agent_mode",
            "parentID",
            "parent_id",
            "agent_id",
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
    
    def _auto_save_loop(self) -> None:
        """Background thread that auto-saves modified sessions."""
        while not self._stop_auto_save.is_set():
            try:
                self._auto_save_sessions()
            except Exception as e:
                logger.error(f"Error in auto-save loop: {str(e)}")
                
            # Sleep for the configured interval
            self._stop_auto_save.wait(self.auto_save_interval)
    
    @synchronized_store
    def _auto_save_sessions(self) -> None:
        """Save all modified sessions."""
        modified_sessions = []
        
        # Find all modified sessions in cache
        for session_id, (session, is_modified) in list(self.sessions.items()):
            if is_modified:
                modified_sessions.append(session)
                
        # Save each modified session
        saved_count = 0
        for session in modified_sessions:
            # save_session owns the modified flag; it stays set if the session
            # changed while it was being written.
            if self.save_session(session):
                saved_count += 1
                    
        # Also ensure current_session is saved if it exists
        # This handles edge cases where current_session might not be in cache
        # or where the modified flag wasn't properly synced
        if self.current_session:
            # Check if current session is in cache
            if self.current_session.id in self.sessions:
                cached_session, is_modified = self.sessions[self.current_session.id]
                # If it's already been saved above, skip
                if is_modified:
                    # This shouldn't happen if the loop above worked, but safety check
                    if self.save_session(self.current_session):
                        saved_count += 1
            else:
                # Current session not in cache - save it
                if self.save_session(self.current_session):
                    saved_count += 1
                    # Add to cache as not modified
                    self._add_to_session_cache(self.current_session.id, self.current_session)
                    
        if saved_count > 0:
            logger.debug(f"Auto-saved {saved_count} session(s)")
    
    @synchronized_store
    def create_session(self) -> Session:
        """
        Create a new empty session.
        
        Returns:
            New Session object
        """
        session = Session()
        # Initialize message count
        session.metadata["message_count"] = 0
        self.sessions[session.id] = (session, True)  # True = modified
        self.current_session = session
        
        # Update the index
        self.session_index[session.id] = {
            "created_at": session.created_at,
            "last_active": session.last_active,
            "message_count": 0,
            "title": f"Session {session.id[-8:]}"
        }
        self._copy_metadata_to_index_entry(
            session.metadata,
            self.session_index[session.id],
        )
        self._save_index(self.session_index)
        
        logger.debug(f"Created new session: {session.id}")
        return session
    
    @synchronized_store
    def load_session(self, session_id: str) -> Optional[Session]:
        """
        Load a session by ID with error recovery.
        
        Args:
            session_id: ID of the session to load
            
        Returns:
            Session object if found, None if not found or unrecoverable
        """
        # Check if already loaded
        if session_id in self.sessions:
            # Move to end of OrderedDict to mark as most recently used
            session, is_modified = self.sessions.pop(session_id)
            self.sessions[session_id] = (session, is_modified)
            self.current_session = session
            return session
            
        # Try primary file
        primary_path = self.base_path / f"{session_id}.{self.format}"
        backup_path = self.base_path / f"{session_id}.{self.format}.bak"
        primary_error: Optional[Exception] = None

        # Check if this is a new session (neither file exists)
        if not primary_path.exists() and not backup_path.exists():
            logger.debug(f"Session {session_id} does not exist - this appears to be a new session")
            return None  # Return None so caller can create a new session

        try:
            # Try loading from primary file
            session = self._load_from_file(primary_path)
            if session and session.validate():
                self._add_to_session_cache(session_id, session)
                self.current_session = session
                logger.debug(f"Loaded session from primary file: {session_id}")
                return session
            elif primary_path.exists():
                # File exists but failed to load/validate - actual error
                raise ValueError(f"Session file exists but failed to load or validate: {primary_path}")
        except Exception as e:
            primary_error = e
            logger.error(f"Error loading session {session_id} from primary file ({primary_path}): {str(e)}", exc_info=True)

        # The primary is missing or unusable: fall back to the backup, whichever
        # of those it was.
        try:
            if backup_path.exists():
                logger.info(f"Attempting to restore session {session_id} from backup")
                session = self._load_from_file(backup_path)
                if session and session.validate():
                    self._add_to_session_cache(session_id, session)
                    self.current_session = session

                    # Rewrite the primary from the backup. The session is
                    # already loaded, so a failed rewrite only leaves the
                    # primary broken until the next save replaces it.
                    try:
                        atomic_write_text(
                            primary_path, backup_path.read_text(encoding="utf-8")
                        )
                    except OSError:
                        logger.warning(
                            "Restored session %s from backup but could not "
                            "rewrite its primary file %s",
                            session_id,
                            primary_path,
                            exc_info=True,
                        )
                    logger.warning(f"Successfully restored session {session_id} from backup")
                    return session
        except Exception as backup_error:
            logger.error(f"Error loading backup for session {session_id} ({backup_path}): {str(backup_error)}", exc_info=True)

        # If we get here, loading failed despite files existing - create recovery session
        logger.warning(
            f"Could not load session {session_id} despite files existing. "
            f"Primary file: {primary_path.exists()}, Backup file: {backup_path.exists()}. "
            f"Primary error: {type(primary_error).__name__}: {str(primary_error)}"
        )
        return self._create_recovery_session(session_id)
    
    @synchronized_store
    def _add_to_session_cache(self, session_id: str, session: Session) -> None:
        """Add a session to the cache, managing the LRU behavior."""
        # Add to sessions cache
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
    
    def _load_from_file(self, file_path: Path) -> Optional[Session]:
        """
        Load a session from a file.
        
        Args:
            file_path: Path to the session file
            
        Returns:
            Session object or None if file doesn't exist
        """
        if not file_path.exists():
            return None
            
        with _safe_open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        session = Session.from_dict(data)
        
        # Ensure message_count exists in metadata
        if "message_count" not in session.metadata:
            session.metadata["message_count"] = len(session.messages)
            
        return session
    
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
            id=f"recovery_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            metadata={
                "recovered_from": original_id,
                "recovery_time": datetime.now().isoformat(),
                "message_count": 1
            }
        )
        
        # Add recovery notice message
        recovery_message = create_message(
            role="system",
            content=f"This is a recovery session. The original session '{original_id}' could not be loaded due to file corruption or other errors.",
            category=MessageCategory.SYSTEM, 
            metadata={"type": "recovery_notice"}
        )
        session.add_message(recovery_message)
        
        # Store in sessions dict and update index
        self._add_to_session_cache(session.id, session)
        self.session_index[session.id] = {
            "created_at": session.created_at,
            "last_active": session.last_active,
            "message_count": 1,
            "title": f"Recovery of {original_id[-8:]}",
            "recovered_from": original_id
        }
        self._copy_metadata_to_index_entry(
            session.metadata,
            self.session_index[session.id],
        )
        self._save_index(self.session_index)
        
        self.current_session = session
        logger.info(f"Created recovery session {session.id} for failed session {original_id}")
        
        return session
        
    @synchronized_store
    def save_session(self, session: Optional[Session] = None) -> bool:
        """
        Save a session with transaction safety.
        
        Args:
            session: Session to save (defaults to current_session)
            
        Returns:
            True if saved successfully, False otherwise
        """
        # Guard against external tampering with the built-in open during runtime.
        import builtins as _blt
        if getattr(_blt, "open", None) is not _safe_open:
            _blt.open = _safe_open  # type: ignore[attr-defined]
        session = session or self.current_session
        if not session:
            logger.error("No session to save")
            return False
            
        try:
            backup_path = self.base_path / f"{session.id}.{self.format}.bak"
            target_path = self.base_path / f"{session.id}.{self.format}"
            
            # Update session metadata
            session.metadata["message_count"] = len(session.messages)
            session.last_active = datetime.now().isoformat()
            
            # Add token count to metadata - ensure it's calculated from the current state
            token_count = session.total_tokens
            session.metadata["token_count"] = token_count
            
            # Serialize before touching disk; preserve a complete previous version.
            with self._dirty_lock:
                saved_revision = self._revisions.get(session.id, 0)
            serialized = session.to_json()
            if target_path.exists():
                atomic_write_text(backup_path, target_path.read_text(encoding="utf-8"))
            atomic_write_text(target_path, serialized)

            # Update the session index with consistent token information
            self.session_index[session.id] = {
                "created_at": session.created_at,
                "last_active": session.last_active,
                "message_count": session.metadata.get("message_count", 0),
                "token_count": token_count,  # Always include token count
                "title": session.metadata.get("title", f"Session {session.id[-8:]}")
            }
            self._copy_metadata_to_index_entry(
                session.metadata,
                self.session_index[session.id],
            )
            
            # Add link fields and token information for continuation sessions
            if "continued_from" in session.metadata:
                source_id = session.metadata["continued_from"]
                source_tokens = session.metadata.get("source_session_tokens", 0)
                
                self.session_index[session.id]["continued_from"] = source_id
                self.session_index[session.id]["source_session_tokens"] = source_tokens
                self.session_index[session.id]["total_chain_tokens"] = token_count + source_tokens
                
            if "continued_to" in session.metadata:
                self.session_index[session.id]["continued_to"] = session.metadata["continued_to"]
            
            if self._save_index(self.session_index) is False:
                if session.id in self.sessions:
                    self.sessions[session.id] = (session, True)
                return False
            
            # Clean only if nothing changed since the snapshot was taken.
            with self._dirty_lock:
                still_modified = self._revisions.get(session.id, 0) != saved_revision
                if session.id in self.sessions:
                    self.sessions[session.id] = (session, still_modified)
            with self._async_save_lock:
                if not still_modified:
                    self._pending_async_saves.pop(session.id, None)
            
            logger.debug(f"Saved session {session.id} with {token_count} tokens")
            return True
            
        except Exception as e:
            logger.error(f"Error saving session {session.id}: {str(e)}")
            if session.id in self.sessions:
                self.sessions[session.id] = (session, True)
            return False
    
    @synchronized_store
    def check_session_boundary(self, session: Optional[Session] = None) -> bool:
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
    def create_continuation_session(self, source_session: Optional[Session] = None) -> Session:
        """
        Continue a session that reached its message limit.

        The continuation keeps the source session's id, so clients that
        address the conversation by id (TUI, web, ACP) keep working. It
        carries the SYSTEM and CONTEXT messages, a transition marker and the
        most recent history. The full history up to this point is archived
        under a new id; the continuation's ``continued_from`` points at the
        archive and the archive's ``continued_to`` points back.

        Args:
            source_session: Source session to continue from (defaults to current_session)

        Returns:
            The continuation Session (same id as the source)
        """
        source_session = source_session or self.current_session
        if not source_session:
            raise ValueError("No source session provided for continuation")

        live_id = source_session.id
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
        start = len(history) - carry if carry else len(history)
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

        # Index: the archive gets its own entry; the live entry is refreshed
        # by save_session below.
        live_title = self.session_index.get(live_id, {}).get(
            "title", f"Session {live_id[-8:]}"
        )
        self.session_index[archive.id] = {
            "created_at": archive.created_at,
            "last_active": archive.last_active,
            "message_count": len(archive.messages),
            "title": f"{live_title} (archived part {continuation.metadata['continuation_index']})",
            "token_count": source_token_count,
            "continued_to": live_id,
        }
        self._copy_metadata_to_index_entry(
            archive.metadata, self.session_index[archive.id]
        )
        if live_id in self.session_index:
            self.session_index[live_id].pop("continued_to", None)

        # The archive is written first: if that fails, nothing is replaced.
        if not self.save_session(archive):
            self.session_index.pop(archive.id, None)
            raise OSError(f"Could not archive session {live_id}; not continuing")
        self.sessions.pop(archive.id, None)
        self.sessions[live_id] = (continuation, True)
        self.sessions.move_to_end(live_id)
        self.current_session = continuation
        self.mark_session_modified(live_id)
        self.save_session(continuation)

        logger.info(
            f"Continued session {live_id}: archived {len(archive.messages)} messages "
            f"as {archive.id}, carried {len(tail)} recent messages"
        )
        return continuation

    @synchronized_store
    def list_sessions(self, limit: int = 100, offset: int = 0) -> List[Dict]:
        """
        List available sessions with metadata using the index.
        
        Args:
            limit: Maximum number of sessions to return
            offset: Offset for pagination
            
        Returns:
            List of session metadata dictionaries
        """
        # Use the index for efficient listing
        sorted_sessions = sorted(
            self.session_index.items(),
            key=lambda x: x[1].get("last_active", ""),
            reverse=True
        )
        
        # Apply pagination
        paginated = sorted_sessions[offset:offset+limit]
        
        # Format the results with titles from first user messages
        result = []
        for session_id, metadata in paginated:
            session_data = {
                "id": session_id,
                **metadata
            }
            
            # Try to extract a title from the first user message if not already set
            if not session_data.get("title"):
                try:
                    # Check if session is in memory cache first
                    if session_id in self.sessions:
                        session = self.sessions[session_id][0]
                        # Find first user message
                        for msg in session.messages:
                            if msg.role == "user":
                                # Use content as title
                                content = msg.content
                                if isinstance(content, str):
                                    first_line = content.split('\n', 1)[0]
                                    session_data["title"] = (first_line[:37] + '...') if len(first_line) > 40 else first_line
                                    break
                                elif isinstance(content, list) and len(content) > 0:
                                    # Try to extract text from structured content
                                    for item in content:
                                        if isinstance(item, dict) and item.get("type") == "text":
                                            text = item.get("text", "")
                                            first_line = text.split('\n', 1)[0]
                                            session_data["title"] = (first_line[:37] + '...') if len(first_line) > 40 else first_line
                                            break
                                    break
                    else:
                        # If not in memory, check the file (but don't load fully)
                        session_path = self.base_path / f"{session_id}.{self.format}"
                        if not session_path.exists():
                            session_data["title"] = f"Session {session_id[-8:]}"
                            result.append(session_data)
                            continue
                            
                        with _safe_open(session_path, 'r', encoding='utf-8') as f:
                            try:
                                # Load only part of the file to find first user message
                                data = json.load(f)
                                # Look for first user message
                                if "messages" in data:
                                    for msg in data["messages"]:
                                        if msg.get("role") == "user":
                                            content = msg.get("content", "")
                                            if isinstance(content, str):
                                                first_line = content.split('\n', 1)[0]
                                                session_data["title"] = (first_line[:37] + '...') if len(first_line) > 40 else first_line
                                                break
                                            elif isinstance(content, list) and len(content) > 0:
                                                # Try to extract text from structured content
                                                for item in content:
                                                    if isinstance(item, dict) and item.get("type") == "text":
                                                        text = item.get("text", "")
                                                        first_line = text.split('\n', 1)[0]
                                                        session_data["title"] = (first_line[:37] + '...') if len(first_line) > 40 else first_line
                                                        break
                                                break
                            except json.JSONDecodeError:
                                pass
                except Exception as e:
                    logger.debug(f"Error extracting title for session {session_id}: {e}")
                
                # Fallback if we couldn't extract a title
                if not session_data.get("title"):
                    session_data["title"] = f"Session {session_id[-8:]}"
                    
            result.append(session_data)
        
        return result
    
    @synchronized_store
    def delete_session(self, session_id: str) -> bool:
        """
        Delete a session and its files.
        
        Args:
            session_id: ID of the session to delete
            
        Returns:
            True if deleted successfully, False otherwise
        """
        try:
            # Remove from memory
            if session_id in self.sessions:
                del self.sessions[session_id]
            with self._dirty_lock:
                self._revisions.pop(session_id, None)
                
            # Clear current session if it matches
            if self.current_session and self.current_session.id == session_id:
                self.current_session = None
                
            # Remove from index
            if session_id in self.session_index:
                del self.session_index[session_id]
                self._save_index(self.session_index)
                
            # Remove files
            for suffix in [f".{self.format}", f".{self.format}.bak", f".{self.format}.temp"]:
                path = self.base_path / f"{session_id}{suffix}"
                if path.exists():
                    path.unlink()
                    
            logger.info(f"Deleted session {session_id}")
            return True
        except Exception as e:
            logger.error(f"Error deleting session {session_id}: {str(e)}")
            return False
    
    @synchronized_store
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
        self.current_session = session
        self._add_to_session_cache(session.id, session)
        self.mark_session_modified(session.id)
        return self.save_session(session)

    def mark_session_modified(self, session_id: str) -> None:
        """Mark a session as modified in the cache.
        
        If the session is not in the cache but is the current_session,
        it will be added to the cache and marked as modified.
        """
        with self._dirty_lock:
            self._revisions[session_id] = self._revisions.get(session_id, 0) + 1
            if session_id in self.sessions:
                session, _ = self.sessions[session_id]
                self.sessions[session_id] = (session, True)
                return
        if self.current_session and self.current_session.id == session_id:
            # Session not in cache but is current_session - add it
            # This handles edge cases where session was created outside create_session()
            self._add_to_session_cache(session_id, self.current_session)
            self.sessions[session_id] = (self.current_session, True)
            logger.debug(f"Added current_session {session_id} to cache and marked modified")
    
    def request_save(
        self,
        session: Optional[Session] = None,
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
        self.mark_session_modified(target.id)
        delay = max(0.01, float(debounce_seconds))
        with self._async_save_lock:
            self._pending_async_saves[target.id] = target
            if self._async_save_timer is None or not self._async_save_timer.is_alive():
                timer = threading.Timer(delay, self.flush_pending_saves)
                timer.daemon = True
                self._async_save_timer = timer
                timer.start()
        return True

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
            except Exception as exc:
                logger.warning("Deferred session save failed for %s: %s", session.id, exc)
        return flushed

    def __del__(self):
        """Clean up resources."""
        try:
            self.flush_pending_saves()
        except Exception:
            pass
        if hasattr(self, '_stop_auto_save') and hasattr(self, '_auto_save_thread'):
            self._stop_auto_save.set()
            if self._auto_save_thread.is_alive():
                self._auto_save_thread.join(timeout=1.0)
        
        # Auto-save any modified sessions
        try:
            self._auto_save_sessions()
        except Exception as e:
            logger.error(f"Error during cleanup: {str(e)}")
