"""Guarded, same-session transcript replacement for interactive operators."""

from __future__ import annotations

import gzip
import json
import re
import zlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from penguin.system.atomic_storage import atomic_write_text
from penguin.system.checkpoint_manager import CheckpointType, _metadata_from_dict
from penguin.system.session_paths import is_indirect_path, is_session_id, session_path
from penguin.system.state import MessageCategory, Session
from penguin.utils.errors import PenguinError

if TYPE_CHECKING:
    from penguin.system.checkpoint_manager import CheckpointManager

__all__ = ["CheckpointRestoreError", "TranscriptRestore"]


class CheckpointRestoreError(PenguinError):
    """A safe failure code and, when available, an undo checkpoint."""

    def __init__(self, code: str, backup_id: str | None = None) -> None:
        super().__init__(
            code,
            code=code,
            details={"backup_checkpoint_id": backup_id} if backup_id else {},
        )


_CHECKPOINT_ID = re.compile(r"cp_[0-9]{8}_[0-9]{6}_[a-f0-9]{8}")
_MAX_BYTES = 64 * 1024 * 1024
_STORAGE_ERRORS = (
    AttributeError,
    EOFError,
    KeyError,
    OSError,
    RecursionError,
    TypeError,
    ValueError,
    zlib.error,
)


def _snapshot(manager: CheckpointManager, sid: str, key: str) -> Session:
    """Verify the persisted index, file envelope and source before use."""
    if not _CHECKPOINT_ID.fullmatch(key):
        raise CheckpointRestoreError("checkpoint_unavailable")
    record = manager.checkpoint_index.get(key)
    if not record or record.id != key or record.session_id != sid:
        raise CheckpointRestoreError("checkpoint_unavailable")
    folder = manager.checkpoints_path
    path = folder / f"{key}.json.gz"
    if any(is_indirect_path(p) for p in (folder, manager.index_path, path)):
        raise CheckpointRestoreError("checkpoint_unavailable")
    try:
        index = json.loads(manager.index_path.read_text(encoding="utf-8"))
        with gzip.open(path, "rb") as source:
            raw = source.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise CheckpointRestoreError("checkpoint_too_large")
        data = json.loads(raw)
        if (
            _metadata_from_dict(index[key]) != record
            or _metadata_from_dict(data["metadata"]) != record
        ):
            raise CheckpointRestoreError("checkpoint_unavailable")
        payload = data["session"]
        if not payload["messages"] or not is_session_id(payload["id"]):
            raise CheckpointRestoreError("checkpoint_unavailable")
        saved = Session.from_dict(payload)
        if record.type in (CheckpointType.MANUAL, CheckpointType.BRANCH):
            # Manual checkpoints use a new, flattened Session, with the
            # original session at the tail of the recorded lineage.
            meta = saved.metadata
            lineage = meta.get("lineage")
            if (
                meta.get("flattened_snapshot") is not True
                or meta.get("branched_from") != sid
                or not isinstance(lineage, list)
                or not lineage
                or lineage[-1] != sid
            ):
                raise CheckpointRestoreError("checkpoint_unavailable")
        elif saved.id != sid or saved.message_count != record.message_count:
            raise CheckpointRestoreError("checkpoint_unavailable")
        if not saved.validate() or not isinstance(saved.metadata, dict):
            raise CheckpointRestoreError("checkpoint_unavailable")
        return saved
    except _STORAGE_ERRORS as exc:
        raise CheckpointRestoreError("checkpoint_unavailable") from exc


@dataclass(frozen=True)
class TranscriptRestore:
    """Pin both sides of a proposed change across a human confirmation."""

    conversation: Any
    source: Session
    source_json: str
    checkpoint_id: str
    target_json: str

    @classmethod
    def prepare(cls, manager: Any, sid: str, key: str) -> TranscriptRestore:
        """Select only a clean, persisted, default-agent transcript."""
        conversation = manager.agent_sessions.get("default")
        store = manager.session_manager
        checkpoints = manager.checkpoint_manager
        if (
            not is_session_id(sid)
            or conversation is None
            or manager.conversation is not conversation
            or manager.current_agent_id != "default"
            or not checkpoints
            or not checkpoints.config.enabled
            or checkpoints.session_manager is not store
        ):
            raise CheckpointRestoreError("session_unavailable")
        session = conversation.session
        if (
            not session
            or session.id != sid
            or session is not store.current_session
            or session.metadata.get("agent_id") not in (None, "default")
            or not session.messages
        ):
            raise CheckpointRestoreError("session_unavailable")
        with store.transaction():
            store.require_writable_session(session)
            source_json = session.to_json()
            path = session_path(store.base_path, sid, store.format)
            persisted = Session.from_json(path.read_text(encoding="utf-8"))
            if persisted.to_json() != source_json:
                raise CheckpointRestoreError("session_changed")
            target = _snapshot(checkpoints, sid, key)
            return cls(conversation, session, source_json, key, target.to_json())

    def preview(self) -> dict[str, Any]:
        """Return public counts only, never historical message text or titles."""
        return {
            "session_id": self.source.id,
            "checkpoint_id": self.checkpoint_id,
            "current_messages": self.source.message_count,
            "restored_messages": Session.from_json(self.target_json).message_count,
        }

    def _revalidate(self, manager: Any) -> None:
        current = self.prepare(manager, self.source.id, self.checkpoint_id)
        if (
            current.conversation is not self.conversation
            or current.source is not self.source
            or current.source_json != self.source_json
            or current.target_json != self.target_json
        ):
            raise CheckpointRestoreError("session_changed")

    async def apply(self, manager: Any) -> str:
        """Checkpoint and read back the exact original before committing."""
        self._revalidate(manager)
        checkpoints = manager.checkpoint_manager
        backup = await checkpoints.create_checkpoint(
            self.source,
            self.source.messages[-1],
            CheckpointType.ROLLBACK,
            name="Before operator-approved transcript restore",
        )
        if not backup:
            raise CheckpointRestoreError("backup_failed")
        try:
            undo = _snapshot(checkpoints, self.source.id, backup)
            if (
                checkpoints.checkpoint_index[backup].type is not CheckpointType.ROLLBACK
                or undo.to_json() != self.source_json
            ):
                raise CheckpointRestoreError("backup_failed")
        except CheckpointRestoreError as exc:
            raise CheckpointRestoreError("backup_failed") from exc
        # No await from the final comparison to publication. Both stores
        # and the active conversation see either the old or the new state.
        with manager.session_manager.transaction():
            self._revalidate(manager)
            self._publish(manager.session_manager, backup)
        return backup

    def _publish(self, store: Any, backup: str) -> None:
        sid = self.source.id
        path = session_path(store.base_path, sid, store.format)
        original = path.read_text(encoding="utf-8")
        previous = store.session_index.get(sid)
        # Never roll back agent ownership, project settings, tool receipts
        # or provider history. Only the transcript comes from the checkpoint.
        replacement = replace(
            self.source,
            metadata=self.source.metadata.copy(),
            messages=Session.from_json(self.target_json).messages,
        )
        try:
            if not store.save_session(replacement):
                raise OSError("Transcript save failed")
        except _STORAGE_ERRORS as exc:
            # An index failure can follow a successful primary file replace.
            # Restore that file before releasing the cross-process lock.
            if previous is not None:
                store.session_index[sid] = previous
            else:
                store.session_index.pop(sid, None)
            try:
                if path.read_text(encoding="utf-8") != original:
                    atomic_write_text(path, original)
            except _STORAGE_ERRORS as recovery:
                raise CheckpointRestoreError("recovery_required", backup) from recovery
            raise CheckpointRestoreError("restore_failed", backup) from exc
        store.current_session = self.conversation.session = replacement
        self.conversation.system_prompt_sent = any(
            message.category is MessageCategory.SYSTEM
            for message in replacement.messages
        )
        self.conversation._modified = False
