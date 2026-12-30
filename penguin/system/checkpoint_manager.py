"""
Checkpoint management for Penguin conversation system.

This module implements the conversation plane auto-checkpointing from V2.1 plan:
- Automatic checkpoint creation on every message
- Snapshots taken when requested; files written off the event loop
- Retention policies for storage management
- Rollback and branching functionality
"""

import asyncio
import gzip
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from penguin.system.state import Message, MessageCategory, Session

__all__ = [
    "CheckpointConfig",
    "CheckpointManager",
    "CheckpointMetadata",
    "CheckpointType",
]

logger = logging.getLogger(__name__)


class CheckpointType(Enum):
    """Types of checkpoints that can be created."""

    AUTO = "auto"  # Automatic checkpoint every N messages
    MANUAL = "manual"  # User-created checkpoint with optional name
    BRANCH = "branch"  # Checkpoint created when branching
    ROLLBACK = "rollback"  # Checkpoint created before rollback


@dataclass
class CheckpointConfig:
    """Configuration for checkpoint behavior."""

    enabled: bool = True
    frequency: int = 1  # Checkpoint every N messages
    planes: Dict[str, bool] = field(
        default_factory=lambda: {
            "conversation": True,
            "tasks": False,  # Will be enabled in Phase 2
            "code": False,  # Will be enabled in Phase 3
        }
    )
    retention: Dict[str, int] = field(
        default_factory=lambda: {
            "keep_all_hours": 24,
            "keep_every_nth": 10,
            "max_age_days": 30,
        }
    )
    max_auto_checkpoints: int = 1000  # Hard limit on auto checkpoints


@dataclass
class CheckpointMetadata:
    """Metadata for a checkpoint."""

    id: str
    type: CheckpointType
    created_at: str
    session_id: str
    message_id: str
    message_count: int
    name: Optional[str] = None
    description: Optional[str] = None
    parent_checkpoint: Optional[str] = None
    branch_point: Optional[str] = None
    auto: bool = True


class CheckpointManager:
    """
    Manages conversation checkpoints.

    Implements the V2.1 conversation plane checkpointing:
    - Auto-checkpoint every message (configurable frequency)
    - Snapshot at request time, file written on a worker thread
    - Retention policies for storage management
    - Rollback and branching functionality
    """

    def __init__(
        self,
        workspace_path: Path,
        session_manager,
        config: Optional[CheckpointConfig] = None,
    ):
        """
        Initialize the checkpoint manager.

        Args:
            workspace_path: Base workspace directory
            session_manager: SessionManager instance for lineage operations
            config: Checkpoint configuration
        """
        self.workspace_path = Path(workspace_path)
        self.session_manager = session_manager
        self.config = config or CheckpointConfig()

        # Setup checkpoint storage
        self.checkpoints_path = self.workspace_path / "checkpoints"
        self.checkpoints_path.mkdir(exist_ok=True)

        # A cache of the metadata stored in each checkpoint file.
        self.index_path = self.checkpoints_path / "checkpoint_index.json"
        self.checkpoint_index: Dict[str, CheckpointMetadata] = {}
        self._payload_lock = threading.Lock()
        self._index_write_lock = threading.Lock()
        self._pending_index_payload: str | None = None
        self._index_dirty = False
        self._last_created_at: datetime | None = None
        self._cleanup_task: asyncio.Task[int] | None = None
        self._cleanup_requested = False
        self._deleting_ids: set[str] = set()
        self._load_checkpoint_index()

        # Automatic checkpoints being written in the background, kept so the
        # tasks are not garbage-collected before they finish.
        self._pending_writes: Set[asyncio.Task] = set()

        # Message counter for frequency control
        self._message_counter = 0

        logger.info(
            f"CheckpointManager initialized with {len(self.checkpoint_index)} existing checkpoints"
        )

    def should_checkpoint(self, message: Message) -> bool:
        """
        Determine if this message should trigger a checkpoint.

        Args:
            message: The message to evaluate

        Returns:
            True if a checkpoint should be created
        """
        if not self.config.enabled or not self.config.planes.get("conversation", True):
            return False

        # Skip certain system messages
        if message.category == MessageCategory.SYSTEM:
            # Only checkpoint system messages that are action results or important markers
            important_markers = [
                "action executed",
                "session transition",
                "iteration marker",
            ]
            if not any(
                marker in message.content.lower() for marker in important_markers
            ):
                return False

        # Apply frequency filter
        self._message_counter += 1
        return (self._message_counter % self.config.frequency) == 0

    async def create_checkpoint(
        self,
        session: Session,
        message: Message,
        checkpoint_type: CheckpointType = CheckpointType.AUTO,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[str]:
        """
        Write a checkpoint of ``session`` as it is now.

        The snapshot is taken before this coroutine first suspends, so later
        messages are not included.

        Args:
            session: Current session to checkpoint
            message: The message that triggered the checkpoint
            checkpoint_type: Type of checkpoint being created
            name: Optional name for manual checkpoints
            description: Optional description

        Returns:
            The checkpoint id once its file exists, or None if it was not written.
        """
        if not self.config.enabled:
            return None

        metadata = self._new_metadata(
            session, message, checkpoint_type, name, description
        )
        stored = session
        if checkpoint_type in (CheckpointType.BRANCH, CheckpointType.MANUAL):
            stored = await self._build_flat_snapshot(session)
        snapshot = self._serialise(metadata, stored)
        if snapshot is None:
            return None
        return await self._store(metadata, snapshot)

    def checkpoint_in_background(
        self, session: Session, message: Message
    ) -> Optional[asyncio.Task]:
        """Take an automatic checkpoint of ``session`` as it is now.

        The snapshot is taken before this returns. With an event loop running,
        the file is written on a worker thread and the returned task finishes
        when it is; without one, it is written here and None is returned.
        """
        if not self.config.enabled:
            return None

        metadata = self._new_metadata(session, message, CheckpointType.AUTO, None, None)
        snapshot = self._serialise(metadata, session)
        if snapshot is None:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                self._write_checkpoint_file(metadata.id, snapshot)
            except OSError as exc:
                logger.error("Could not write checkpoint %s: %s", metadata.id, exc)
                return None
            self.checkpoint_index[metadata.id] = metadata
            self._index_dirty = True
            self._perform_cleanup_sync(apply_thinning=False)
            if self._index_dirty:
                self._save_checkpoint_index()
            return None

        task = loop.create_task(self._store(metadata, snapshot))
        self._pending_writes.add(task)
        task.add_done_callback(self._pending_writes.discard)
        return task

    async def _store(self, metadata: CheckpointMetadata, snapshot: str) -> str | None:
        """Write the file on a worker thread, index it, and enforce retention."""
        try:
            await asyncio.to_thread(self._write_checkpoint_file, metadata.id, snapshot)
        except OSError as exc:
            logger.error("Could not write checkpoint %s: %s", metadata.id, exc)
            return None
        self.checkpoint_index[metadata.id] = metadata
        self._index_dirty = True
        if metadata.type == CheckpointType.AUTO:
            await self._ensure_auto_retention()
        await self._wait_for_index_flush()
        return metadata.id

    def _new_metadata(
        self,
        session: Session,
        message: Message,
        checkpoint_type: CheckpointType,
        name: str | None,
        description: str | None,
    ) -> CheckpointMetadata:
        now = datetime.now()
        if self._last_created_at is not None and now <= self._last_created_at:
            now = self._last_created_at + timedelta(microseconds=1)
        self._last_created_at = now
        checkpoint_id = f"cp_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        return CheckpointMetadata(
            id=checkpoint_id,
            type=checkpoint_type,
            created_at=now.isoformat(),
            session_id=session.id,
            message_id=message.id,
            message_count=len(session.messages),
            name=name,
            description=description,
            auto=(checkpoint_type == CheckpointType.AUTO),
        )

    def _serialise(
        self, metadata: CheckpointMetadata, session: Session
    ) -> Optional[str]:
        """Return the checkpoint as JSON text, or None if it cannot be encoded."""
        try:
            return json.dumps(
                {
                    "metadata": _metadata_to_dict(metadata),
                    "session": session.to_dict(),
                }
            )
        except (TypeError, ValueError) as exc:
            logger.error("Could not encode checkpoint %s: %s", metadata.id, exc)
            return None

    def _write_checkpoint_file(self, checkpoint_id: str, snapshot: str) -> None:
        """Write a checkpoint file; it appears under its name only when complete."""
        path = self.checkpoints_path / f"{checkpoint_id}.json.gz"
        partial = path.with_name(f"{checkpoint_id}.partial")
        partial.write_bytes(gzip.compress(snapshot.encode("utf-8")))
        partial.replace(path)

    def _add_to_index(self, metadata: CheckpointMetadata) -> None:
        self.checkpoint_index[metadata.id] = metadata
        self._save_checkpoint_index()

    async def rollback_to_checkpoint(self, checkpoint_id: str) -> bool:
        """
        Rollback conversation to a specific checkpoint.

        Args:
            checkpoint_id: ID of the checkpoint to rollback to

        Returns:
            True if successful, False otherwise
        """
        try:
            # Load checkpoint metadata
            if (
                checkpoint_id not in self.checkpoint_index
                or checkpoint_id in self._deleting_ids
            ):
                logger.error(f"Checkpoint {checkpoint_id} not found in index")
                return False

            metadata = self.checkpoint_index[checkpoint_id]

            # Load the checkpoint session
            checkpoint_session = await self._load_checkpoint_session(checkpoint_id)
            if not checkpoint_session:
                logger.error(f"Failed to load checkpoint session {checkpoint_id}")
                return False

            # Create rollback checkpoint of current state first
            current_session = self.session_manager.current_session
            if current_session:
                # Find the last message for rollback checkpoint
                if current_session.messages:
                    last_message = current_session.messages[-1]
                    await self.create_checkpoint(
                        current_session,
                        last_message,
                        CheckpointType.ROLLBACK,
                        name=f"Before rollback to {checkpoint_id[:8]}",
                    )

            # Restore the checkpoint session
            self.session_manager.current_session = checkpoint_session

            logger.info(f"Rolled back to checkpoint {checkpoint_id}")
            return True

        except Exception as e:
            logger.error(f"Error rolling back to checkpoint {checkpoint_id}: {e}")
            return False

    async def branch_from_checkpoint(
        self,
        checkpoint_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[str]:
        """
        Create a new branch from a checkpoint.

        Args:
            checkpoint_id: ID of the checkpoint to branch from
            name: Optional name for the branch
            description: Optional description

        Returns:
            New branch checkpoint ID if successful, None otherwise
        """
        try:
            # Load the source checkpoint
            if (
                checkpoint_id not in self.checkpoint_index
                or checkpoint_id in self._deleting_ids
            ):
                logger.error(f"Checkpoint {checkpoint_id} not found")
                return None

            source_session = await self._load_checkpoint_session(checkpoint_id)
            if not source_session:
                logger.error(f"Failed to load checkpoint session {checkpoint_id}")
                return None

            # Create a new session with flattened snapshot
            branch_session = await self._build_flat_snapshot(source_session)

            # Update metadata for branching
            branch_session.metadata["branched_from"] = checkpoint_id
            branch_session.metadata["branch_point"] = self.checkpoint_index[
                checkpoint_id
            ].message_id
            source_metadata = (
                source_session.metadata
                if isinstance(source_session.metadata, dict)
                else {}
            )
            if isinstance(source_metadata.get("directory"), str):
                branch_session.metadata["directory"] = source_metadata["directory"]
            if isinstance(name, str) and name.strip():
                branch_session.metadata["title"] = name.strip()
            elif (
                isinstance(source_metadata.get("title"), str)
                and source_metadata["title"].strip()
            ):
                branch_session.metadata["title"] = (
                    f"{source_metadata['title'].strip()} (branch)"
                )

            # Create branch checkpoint
            if branch_session.messages:
                last_message = branch_session.messages[-1]
                branch_checkpoint_id = await self.create_checkpoint(
                    branch_session,
                    last_message,
                    CheckpointType.BRANCH,
                    name=name or f"Branch from {checkpoint_id[:8]}",
                    description=description,
                )

                # Set as current session
                self.session_manager.current_session = branch_session

                logger.info(
                    f"Created branch {branch_checkpoint_id} from checkpoint {checkpoint_id}"
                )
                return branch_checkpoint_id

            return None

        except Exception as e:
            logger.error(f"Error branching from checkpoint {checkpoint_id}: {e}")
            return None

    def list_checkpoints(
        self,
        session_id: Optional[str] = None,
        checkpoint_type: Optional[CheckpointType] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """
        List available checkpoints with optional filtering.

        Args:
            session_id: Filter by session ID
            checkpoint_type: Filter by checkpoint type
            limit: Maximum number of checkpoints to return

        Returns:
            List of checkpoint information
        """
        checkpoints = []

        for cp_id, metadata in self.checkpoint_index.items():
            if (
                cp_id in self._deleting_ids
                or not (self.checkpoints_path / f"{cp_id}.json.gz").is_file()
            ):
                continue
            # Apply filters
            if session_id and metadata.session_id != session_id:
                continue
            if checkpoint_type and metadata.type != checkpoint_type:
                continue

            checkpoints.append(
                {
                    "id": cp_id,
                    "type": metadata.type.value,
                    "created_at": metadata.created_at,
                    "session_id": metadata.session_id,
                    "message_count": metadata.message_count,
                    "name": metadata.name,
                    "description": metadata.description,
                    "auto": metadata.auto,
                }
            )

        # Sort by creation time (newest first)
        checkpoints.sort(key=lambda x: x["created_at"], reverse=True)

        return checkpoints[:limit]

    async def cleanup_old_checkpoints(self) -> int:
        """
        Clean up old checkpoints according to retention policy.

        Returns:
            Number of checkpoints cleaned up
        """
        loop = asyncio.get_running_loop()
        while (
            self._cleanup_task is not None
            and not self._cleanup_task.done()
            and self._cleanup_task.get_loop() is loop
        ):
            await asyncio.shield(self._cleanup_task)

        task = loop.create_task(self._run_explicit_cleanup())
        self._cleanup_task = task
        task.add_done_callback(_consume_task_result)
        cleaned_count = await task
        logger.info("Cleaned up %s old checkpoints", cleaned_count)
        return cleaned_count

    async def _run_explicit_cleanup(self) -> int:
        """Run a full explicit cleanup pass and clear active cleanup tracking."""
        try:
            return await self._perform_cleanup(apply_thinning=True)
        finally:
            if self._cleanup_task is asyncio.current_task():
                self._cleanup_task = None

    def collect_lineage(self, session_id: str) -> List[str]:
        """
        Collect the full lineage of a session following 'continued_from' links.

        Args:
            session_id: ID of the session to trace

        Returns:
            List of session IDs from root to the given session
        """
        chain = []
        current = session_id

        while current:
            chain.insert(0, current)
            # Get the continued_from link from session index
            session_info = self.session_manager.session_index.get(current, {})
            current = session_info.get("continued_from")

        return chain

    async def _build_flat_snapshot(self, tail_session: Session) -> Session:
        """
        Build a flattened snapshot containing the complete conversation history.

        Args:
            tail_session: The session to build snapshot from

        Returns:
            New session with flattened message history
        """
        # Collect lineage
        lineage = self.collect_lineage(tail_session.id)

        # Create new session for the snapshot
        merged_session = Session(
            metadata={
                "branched_from": tail_session.id,
                "lineage": lineage,
                "flattened_snapshot": True,
                "original_created_at": lineage[0]
                if lineage
                else tail_session.created_at,
            }
        )

        # Merge messages from all sessions in lineage
        for session_id in lineage:
            if session_id == tail_session.id:
                # Use the tail session directly
                source_session = tail_session
            else:
                # Load the session
                source_session = self.session_manager.load_session(session_id)

            if source_session:
                for message in source_session.messages:
                    # Create a copy of the message
                    merged_message = Message(
                        role=message.role,
                        content=message.content,
                        category=message.category,
                        id=message.id,
                        timestamp=message.timestamp,
                        metadata=message.metadata.copy(),
                        tokens=message.tokens,
                    )
                    merged_session.add_message(merged_message)

        # Deduplicate system messages (keep only the latest of each type)
        await self._dedupe_system_messages(merged_session)

        return merged_session

    async def _dedupe_system_messages(self, session: Session) -> None:
        """
        Remove duplicate system messages, keeping only the latest of each type.

        Args:
            session: Session to deduplicate
        """
        seen_system_types = set()
        messages_to_keep = []

        # Process messages in reverse order to keep latest
        for message in reversed(session.messages):
            if message.category == MessageCategory.SYSTEM:
                msg_type = message.metadata.get("type", "generic")
                if msg_type not in seen_system_types:
                    seen_system_types.add(msg_type)
                    messages_to_keep.append(message)
            else:
                messages_to_keep.append(message)

        # Restore original order
        session.messages = list(reversed(messages_to_keep))

    async def _load_checkpoint_session(self, checkpoint_id: str) -> Optional[Session]:
        """
        Load a session from a checkpoint file.

        Args:
            checkpoint_id: ID of the checkpoint to load

        Returns:
            Session object if successful, None otherwise
        """
        try:
            checkpoint_file = self.checkpoints_path / f"{checkpoint_id}.json.gz"

            if not checkpoint_file.exists():
                logger.error(f"Checkpoint file not found: {checkpoint_file}")
                return None

            # Load and decompress
            with open(checkpoint_file, "rb") as f:
                compressed_data = f.read()

            data = json.loads(gzip.decompress(compressed_data).decode("utf-8"))

            # Extract session data
            session_data = data.get("session", {})
            return Session.from_dict(session_data)

        except Exception as e:
            logger.error(f"Error loading checkpoint {checkpoint_id}: {e}")
            return None

    async def _ensure_auto_retention(self) -> None:
        """Enforce automatic retention off the hot path without overlapping passes."""
        if not self._select_checkpoints_to_delete(apply_thinning=False):
            return

        loop = asyncio.get_running_loop()
        task = self._cleanup_task
        if task is not None and not task.done() and task.get_loop() is loop:
            self._cleanup_requested = True
            await asyncio.shield(task)
            if not self._select_checkpoints_to_delete(apply_thinning=False):
                return

        task = self._cleanup_task
        if task is None or task.done() or task.get_loop() is not loop:
            self._cleanup_requested = True
            task = loop.create_task(self._drain_auto_cleanup())
            self._cleanup_task = task
            task.add_done_callback(_consume_task_result)
        else:
            self._cleanup_requested = True
        await asyncio.shield(task)

    async def _drain_auto_cleanup(self) -> int:
        """Run coalesced automatic cleanup passes until no more pruning is needed."""
        total_cleaned = 0
        try:
            while self._cleanup_requested:
                self._cleanup_requested = False
                cleaned = await self._perform_cleanup(apply_thinning=False)
                total_cleaned += cleaned
                if cleaned == 0:
                    break
            return total_cleaned
        finally:
            if self._cleanup_task is asyncio.current_task():
                self._cleanup_task = None

    def _protected_checkpoint_ids(
        self,
        auto_checkpoints: list[tuple[str, CheckpointMetadata, datetime]],
    ) -> set[str]:
        """Return automatic checkpoint IDs that must be preserved during pruning."""
        protected: set[str] = set()

        for metadata in self.checkpoint_index.values():
            if metadata.type != CheckpointType.AUTO and metadata.parent_checkpoint:
                protected.add(metadata.parent_checkpoint)

        active_session_ids: set[str] = set()
        if self.session_manager is not None:
            current_session = getattr(self.session_manager, "current_session", None)
            if current_session is not None:
                session_id = getattr(current_session, "id", None)
                if isinstance(session_id, str) and session_id:
                    active_session_ids.add(session_id)
                metadata_dict = getattr(current_session, "metadata", None)
                if isinstance(metadata_dict, dict):
                    branched_from = metadata_dict.get("branched_from")
                    if isinstance(branched_from, str) and branched_from:
                        protected.add(branched_from)

            sessions_cache = getattr(self.session_manager, "sessions", None)
            if isinstance(sessions_cache, dict):
                for entry in sessions_cache.values():
                    session_obj = entry[0] if isinstance(entry, tuple) else entry
                    metadata_dict = getattr(session_obj, "metadata", None)
                    if isinstance(metadata_dict, dict):
                        branched_from = metadata_dict.get("branched_from")
                        if isinstance(branched_from, str) and branched_from:
                            protected.add(branched_from)

        if active_session_ids and self.config.max_auto_checkpoints >= 1:
            for cp_id, metadata, _ in reversed(auto_checkpoints):
                if metadata.session_id in active_session_ids:
                    protected.add(cp_id)
                    break

        return protected

    def _select_checkpoints_to_delete(self, *, apply_thinning: bool) -> list[str]:
        """Compute ordered automatic checkpoint IDs eligible for deletion."""
        now = datetime.now()
        retention = (
            self.config.retention if isinstance(self.config.retention, dict) else {}
        )
        keep_all_hours = retention.get("keep_all_hours", 24)
        keep_every_nth = max(1, int(retention.get("keep_every_nth", 10)))
        max_age_days = retention.get("max_age_days", 30)
        max_auto = max(0, int(self.config.max_auto_checkpoints))

        recent_cutoff = now - timedelta(hours=keep_all_hours)
        old_cutoff = now - timedelta(days=max_age_days)

        auto_checkpoints: list[tuple[str, CheckpointMetadata, datetime]] = []
        for cp_id, metadata in self.checkpoint_index.items():
            if metadata.type != CheckpointType.AUTO or cp_id in self._deleting_ids:
                continue
            created_at = _parse_created_at(metadata.created_at)
            if created_at is None:
                logger.warning(
                    "Skipping checkpoint %s with unreadable timestamp %r",
                    cp_id,
                    metadata.created_at,
                )
                continue
            auto_checkpoints.append((cp_id, metadata, created_at))

        auto_checkpoints.sort(key=lambda item: (item[2], item[0]))
        protected = self._protected_checkpoint_ids(auto_checkpoints)

        to_delete: list[str] = []
        to_delete_set: set[str] = set()

        for i, (cp_id, _metadata, created_at) in enumerate(auto_checkpoints):
            if cp_id in protected:
                continue
            if created_at < old_cutoff:
                to_delete.append(cp_id)
                to_delete_set.add(cp_id)
                continue
            if not apply_thinning or created_at >= recent_cutoff:
                continue
            if i % keep_every_nth != 0:
                to_delete.append(cp_id)
                to_delete_set.add(cp_id)

        remaining = [item for item in auto_checkpoints if item[0] not in to_delete_set]
        if len(remaining) > max_auto:
            excess_count = len(remaining) - max_auto
            for cp_id, _metadata, _created_at in remaining:
                if excess_count <= 0:
                    break
                if cp_id in protected:
                    continue
                to_delete.append(cp_id)
                to_delete_set.add(cp_id)
                excess_count -= 1

        return to_delete

    def _unlink_checkpoint_files(self, checkpoint_ids: list[str]) -> list[str]:
        """Remove checkpoint files on disk and return IDs safe to drop from index."""
        removed: list[str] = []
        for cp_id in checkpoint_ids:
            checkpoint_file = self.checkpoints_path / f"{cp_id}.json.gz"
            try:
                checkpoint_file.unlink(missing_ok=True)
            except OSError as exc:
                logger.error("Error deleting checkpoint %s: %s", cp_id, exc)
                continue
            removed.append(cp_id)
            logger.debug("Deleted checkpoint: %s", cp_id)
        return removed

    def _perform_cleanup_sync(self, *, apply_thinning: bool = True) -> int:
        """Synchronously prune automatic checkpoints (used when no loop is running)."""
        try:
            to_delete = self._select_checkpoints_to_delete(
                apply_thinning=apply_thinning
            )
            if not to_delete:
                return 0
            self._deleting_ids.update(to_delete)
            try:
                removed_ids = self._unlink_checkpoint_files(to_delete)
                if not removed_ids:
                    return 0
                for cp_id in removed_ids:
                    self.checkpoint_index.pop(cp_id, None)
                self._save_checkpoint_index()
                return len(removed_ids)
            finally:
                self._deleting_ids.difference_update(to_delete)
        except Exception as exc:
            logger.error("Error during checkpoint cleanup: %s", exc)
            return 0

    async def _perform_cleanup(self, *, apply_thinning: bool = True) -> int:
        """
        Perform cleanup of old checkpoints according to retention policy.

        Returns:
            Number of checkpoints cleaned up
        """
        try:
            to_delete = self._select_checkpoints_to_delete(
                apply_thinning=apply_thinning
            )
            if not to_delete:
                return 0

            self._deleting_ids.update(to_delete)
            try:
                removed_ids = await asyncio.to_thread(
                    self._unlink_checkpoint_files, to_delete
                )
                if not removed_ids:
                    return 0
                for cp_id in removed_ids:
                    self.checkpoint_index.pop(cp_id, None)
                await self._save_checkpoint_index_async()
                return len(removed_ids)
            finally:
                self._deleting_ids.difference_update(to_delete)

        except Exception as e:
            logger.error(f"Error during checkpoint cleanup: {e}")
            return 0

    async def _delete_checkpoint(self, checkpoint_id: str) -> None:
        """
        Delete a checkpoint file and remove from index.

        Args:
            checkpoint_id: ID of the checkpoint to delete
        """
        try:
            removed_ids = await asyncio.to_thread(
                self._unlink_checkpoint_files, [checkpoint_id]
            )
            if removed_ids and checkpoint_id in self.checkpoint_index:
                del self.checkpoint_index[checkpoint_id]
                await self._save_checkpoint_index_async()

        except Exception as e:
            logger.error(f"Error deleting checkpoint {checkpoint_id}: {e}")

    def _load_checkpoint_index(self) -> None:
        """Load the index; rebuild it from the checkpoint files if unreadable.

        The index only caches the metadata each checkpoint file already holds,
        so an unreadable index is set aside, not overwritten, and rebuilt.
        """
        if not self.index_path.exists():
            return
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("the index is not a JSON object")
        except (OSError, ValueError) as exc:
            corrupt = self.index_path.with_name(f"{self.index_path.name}.corrupt")
            logger.error(
                "Checkpoint index unreadable (%s); keeping it as %s and "
                "rebuilding from checkpoint files",
                exc,
                corrupt.name,
            )
            try:
                self.index_path.replace(corrupt)
            except OSError as move_error:
                logger.error("Could not set the index aside: %s", move_error)
            self._rebuild_index()
            return

        for cp_id, entry in data.items():
            if not (self.checkpoints_path / f"{cp_id}.json.gz").is_file():
                continue
            try:
                self.checkpoint_index[cp_id] = _metadata_from_dict(entry)
            except (TypeError, ValueError, KeyError) as exc:
                logger.warning(
                    "Skipping unreadable checkpoint entry %s: %s", cp_id, exc
                )

    def _rebuild_index(self) -> None:
        """Index every readable checkpoint file and save the result."""
        for path in sorted(self.checkpoints_path.glob("*.json.gz")):
            try:
                data = json.loads(gzip.decompress(path.read_bytes()))
                metadata = _metadata_from_dict(data["metadata"])
            except (OSError, EOFError, ValueError, TypeError, KeyError) as exc:
                logger.warning("Skipping unreadable checkpoint %s: %s", path.name, exc)
                continue
            self.checkpoint_index[metadata.id] = metadata
        self._save_checkpoint_index()

    def _stage_index_payload(self) -> None:
        """Snapshot the current checkpoint index for serialized atomic persistence."""
        index_data = {
            cp_id: _metadata_to_dict(metadata)
            for cp_id, metadata in self.checkpoint_index.items()
        }
        payload = json.dumps(index_data, indent=2)
        with self._payload_lock:
            self._pending_index_payload = payload
        self._index_dirty = False

    def _flush_index_payload(self) -> None:
        """Write the latest staged checkpoint index atomically under a lock."""
        with self._index_write_lock:
            while True:
                with self._payload_lock:
                    payload = self._pending_index_payload
                    self._pending_index_payload = None
                if payload is None:
                    return
                temp_path = self.index_path.with_name(
                    f"{self.index_path.name}.{uuid.uuid4().hex[:8]}.tmp"
                )
                try:
                    temp_path.write_text(payload, encoding="utf-8")
                    temp_path.replace(self.index_path)
                except Exception as e:
                    temp_path.unlink(missing_ok=True)
                    logger.error(f"Error saving checkpoint index: {e}")
                    return

    def _save_checkpoint_index(self) -> None:
        """Save the checkpoint index to disk."""
        try:
            self._stage_index_payload()
            self._flush_index_payload()
        except Exception as e:
            logger.error(f"Error saving checkpoint index: {e}")

    async def _save_checkpoint_index_async(self) -> None:
        """Persist the checkpoint index off the event loop."""
        try:
            self._stage_index_payload()
            await asyncio.to_thread(self._flush_index_payload)
        except Exception as e:
            logger.error(f"Error saving checkpoint index: {e}")

    async def _wait_for_index_flush(self) -> None:
        """Ensure any staged or in-flight checkpoint index write has hit disk."""
        if self._index_dirty:
            await self._save_checkpoint_index_async()
            return
        with self._payload_lock:
            has_pending = self._pending_index_payload is not None
        if has_pending or self._index_write_lock.locked():
            await asyncio.to_thread(self._flush_index_payload)


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """Prevent unhandled exception warnings when all waiters are cancelled."""
    if not task.cancelled():
        task.exception()


def _parse_created_at(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into a naive local datetime."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone().replace(tzinfo=None)
    return parsed


def _metadata_to_dict(metadata: CheckpointMetadata) -> Dict[str, Any]:
    data = metadata.__dict__.copy()
    data["type"] = metadata.type.value
    return data


def _metadata_from_dict(data: Dict[str, Any]) -> CheckpointMetadata:
    fields = dict(data)
    fields["type"] = CheckpointType(fields["type"])
    return CheckpointMetadata(**fields)
