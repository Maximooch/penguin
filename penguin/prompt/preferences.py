"""Small, versioned prompt preferences beside their owning conversation."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from penguin.security.approval_owner import approval_owner
from penguin.system.atomic_storage import atomic_write_text
from penguin.system.session_paths import is_indirect_path, is_session_id, session_path
from penguin.system.session_preferences import (
    MAX_PREFERENCE_BYTES,
    preference_path,
    read_preferences,
)

from .controls import PromptDimensions, PromptMissing, PromptUnavailable
from .profiles import normalize_prompt_mode

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from .session import PromptSnapshot

__all__ = ["PreferenceRecord", "prompt_record"]

logger = logging.getLogger(__name__)

_Key = tuple[str, str]
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class _Choice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    nonce: str = Field(pattern=r"^[a-f0-9]{32}$")
    mode: str = Field(max_length=48)
    dimensions: PromptDimensions

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, value: str) -> str:
        return normalize_prompt_mode(value)


class _Preferences(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal[1]
    incarnation: _Digest
    choices: dict[_Digest, _Choice]


def _digest(*items: object) -> str:
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class PreferenceRecord:
    """A record valid only for the duration of the session store transaction."""

    key: _Key
    path: Path
    principal: str
    document: _Preferences
    original: str | None

    @property
    def choice(self) -> _Choice | None:
        """Return just this credential and agent's selection."""
        return self.document.choices.get(self.principal)

    def revision(self, snapshot: PromptSnapshot) -> str:
        """Include changes to installation defaults and prevent ABA updates."""
        return _digest(
            self.document.incarnation,
            self.principal,
            self.choice.nonce if self.choice else None,
            snapshot.rendered.fingerprint,
        )

    def commit(
        self, owner: Any, snapshot: PromptSnapshot
    ) -> tuple[str, dict[str, Any]]:
        """Persist a content-free invalidation event and roll back on ledger failure."""
        from penguin.system.runtime_event_ledger import get_runtime_event_ledger
        from penguin.system.runtime_events import wrap_opencode_event

        entry = _Choice(
            nonce=uuid4().hex,
            mode=snapshot.mode,
            dimensions=PromptDimensions.from_composition(snapshot.composition),
        )
        updated = self.document.model_copy(
            update={"choices": {**self.document.choices, self.principal: entry}}
        )
        serialized = updated.model_dump_json()
        if len(serialized.encode()) > MAX_PREFERENCE_BYTES:
            raise PromptUnavailable("Session preference storage is full")
        event = wrap_opencode_event(
            "session.prompt.updated",
            {"sessionID": self.key[0], "agentID": self.key[1]},
        )
        ledger = get_runtime_event_ledger(owner)
        atomic_write_text(self.path, serialized)
        try:
            if not ledger.append(event["runtime_event"]):
                raise PromptUnavailable("Could not record the change")
        except Exception as exc:
            if self.original is None:
                self.path.unlink(missing_ok=True)
            else:
                atomic_write_text(self.path, self.original)
            logger.warning("Prompt change rolled back (%s)", type(exc).__name__)
            raise PromptUnavailable("Could not record the change") from exc
        result = PreferenceRecord(
            self.key, self.path, self.principal, updated, serialized
        )
        return result.revision(snapshot), event


def _store(owner: Any, key: _Key) -> Any | None:
    manager = getattr(owner, "conversation_manager", None)
    agents = getattr(manager, "agent_session_managers", {})
    if isinstance(agents, dict) and agents:
        return agents.get(key[1])
    return getattr(manager, "session_manager", None) if key[1] == "default" else None


def _load(
    store: Any, path: Path, key: _Key, *, refresh: bool
) -> PreferenceRecord | None:
    sid, agent = key
    if not any(
        session_path(store.base_path, sid, store.format, backup=backup).is_file()
        for backup in (False, True)
    ):
        return None
    result = store.read_session(sid, refresh=refresh)
    if result.status == "corrupt":
        raise PromptUnavailable("Conversation is unreadable")
    session = result.session
    if session is None or session.id != sid:
        return None
    incarnation = _digest(sid, session.created_at)
    document = _Preferences(schema_version=1, incarnation=incarnation, choices={})
    original = read_preferences(path)
    if original is not None:
        stored = _Preferences.model_validate_json(original)
        if stored.incarnation == incarnation:
            document = stored
    principal = _digest("penguin.prompt.v1", agent, approval_owner())
    return PreferenceRecord(key, path, principal, document, original)


@contextmanager
def prompt_record(
    owner: Any, key: _Key, *, required: bool = False, writing: bool = False
) -> Iterator[PreferenceRecord | None]:
    """Serialize changes with session deletion, transfer and peer writers.

    The fast path for an unconfigured session reads no transcript. Only typed
    operations require a persisted session. Embedded clients retain their
    original in-memory settings when there is no session store.
    """
    store = _store(owner, key)
    if (
        store is None
        or not hasattr(store, "base_path")
        or not all(is_session_id(item) for item in key)
    ):
        if required:
            raise PromptMissing("Session not found")
        yield None
        return
    try:
        if is_indirect_path(store.base_path):
            raise PromptUnavailable("Unsafe conversation store")
        path = preference_path(store.base_path, key[0])
        if not required and not writing and not path.exists():
            yield None
            return
        with store.transaction():
            record = _load(store, path, key, refresh=required or writing)
            if required and record is None:
                raise PromptMissing("Session not found")
            yield record
    except (OSError, ValueError, RecursionError) as exc:
        raise PromptUnavailable("Session preferences are unavailable") from exc
