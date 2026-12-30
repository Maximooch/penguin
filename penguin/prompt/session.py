"""Per-core, per-conversation prompt preferences independent of shared clients."""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Any
from weakref import ReferenceType, ref

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context

from .builder import render_prompt
from .controls import PromptConflict, PromptUpdate
from .preferences import PreferenceRecord, prompt_record
from .profiles import resolve_prompt_preset
from .schema import PromptComposition, RenderedPrompt, describe_section

__all__ = [
    "PromptSessions",
    "PromptSnapshot",
    "current_prompt_key",
    "prompt_sessions",
]

_Key = tuple[str, str]


@dataclass(frozen=True)
class PromptSnapshot:
    """One validated set of preferences and the exact text sent for that version."""

    mode: str
    composition: PromptComposition
    rendered: RenderedPrompt

    @property
    def custom(self) -> bool:
        """Keep opaque application prompts separate from public controls."""
        return any(section.name == "custom" for section in self.rendered.sections)

    @classmethod
    def create(
        cls, mode: str, composition: PromptComposition, text: str | None = None
    ) -> PromptSnapshot:
        """Keep caller-provided prompts opaque, including in diagnostics."""

        result = render_prompt(composition)
        if text is not None and text != result.text:
            custom = describe_section("custom", "application", text)
            result = RenderedPrompt(text, (custom,), custom.content_hash)
        return cls(mode, composition, result)


class PromptSessions:
    """Share frozen snapshots across reads, serializing only preference changes."""

    def __init__(self, initial: PromptSnapshot) -> None:
        self._default = initial
        self._sessions: dict[tuple[_Key, str | None], PromptSnapshot] = {}
        self._lock = RLock()
        self._bound: ReferenceType[Any] | None = None

    def bind(self, owner: Any) -> None:
        """Resolve the selected store lazily, after core initialization."""
        self._bound = ref(owner)

    @property
    def _owner(self) -> Any:
        return self._bound() if self._bound else None

    @property
    def default(self) -> PromptSnapshot:
        """Return the installation defaults shared with unconfigured clients."""

        return self._default

    def _active(self, key: _Key, record: PreferenceRecord | None) -> PromptSnapshot:
        local = self._sessions.get((key, approval_owner()))
        if local is not None and local.custom:
            return local
        if record and (choice := record.choice):
            composition = choice.dimensions.apply(self._default.composition)
            return PromptSnapshot.create(choice.mode, composition)
        return local or self._default

    def read(self, key: _Key) -> PromptSnapshot:
        """Take an immutable turn snapshot without activating the conversation."""
        with prompt_record(self._owner, key) as record, self._lock:
            return self._active(key, record)

    def select(
        self,
        key: _Key,
        update: PromptUpdate | None = None,
        *,
        explicit: str | None = None,
    ) -> tuple[PromptSnapshot, str, dict[str, Any] | None]:
        """Read or atomically update a durable, authenticated session selection."""
        owner = self._owner
        with prompt_record(owner, key, required=True) as record, self._lock:
            assert record is not None
            current = self._active(key, record)
            if explicit is not None and explicit != self._default.rendered.text:
                current = PromptSnapshot.create(
                    current.mode, current.composition, explicit
                )
            revision = record.revision(current)
            if update is None:
                return current, revision, None
            if update.expected_revision != revision:
                raise PromptConflict("Prompt changed. Read the current settings first")
            if current.custom or self._default.custom:
                raise PromptConflict("An application owns this session's prompt")
            composition = update.changes.merge(current.composition)
            if composition == current.composition:
                return current, revision, None
            new = PromptSnapshot.create(composition.work_mode, composition)
            revision, event = record.commit(owner, new)
            self._sessions.pop((key, approval_owner()), None)
            return new, revision, event

    def change(
        self,
        key: _Key,
        *,
        mode: str | None = None,
        work_mode: str | None = None,
        style: str | None = None,
        text: str | None = None,
    ) -> PromptSnapshot:
        """Validate an entire change before publishing it to the next turn."""

        owner = self._owner
        with prompt_record(owner, key, writing=True) as record, self._lock:
            current = self._active(key, record)
            fields = current.composition.model_dump()
            if mode is not None:
                preset = resolve_prompt_preset(mode)
                fields.update(
                    work_mode=preset.work_mode,
                    quality_overlays=(
                        *self._default.composition.quality_overlays,
                        *preset.quality_overlays,
                    ),
                )
            if work_mode is not None:
                fields["work_mode"] = work_mode
            if style is not None:
                fields["output_style"] = style
            new = PromptSnapshot.create(
                mode or work_mode or current.mode,
                PromptComposition.model_validate(fields),
                text,
            )
            if record is not None and text is None:
                if current != new:
                    record.commit(owner, new)
                self._sessions.pop((key, approval_owner()), None)
            else:
                self._sessions[(key, approval_owner())] = new
            return new

    def forget(self, session_id: str) -> None:
        """Discard all agent overrides for a deleted or replaced conversation."""

        with self._lock:
            for key in list(self._sessions):
                if key[0][0] == session_id:
                    del self._sessions[key]


def prompt_sessions(owner: Any) -> PromptSessions | None:
    """Return the installed registry, leaving legacy embedded owners supported."""

    value = getattr(owner, "_prompt_sessions", None)
    return value if isinstance(value, PromptSessions) else None


def current_prompt_key(owner: Any) -> _Key:
    """Use the verified execution context or the CLI's active local conversation."""

    scope = get_current_execution_context()
    manager = getattr(owner, "conversation_manager", None)
    session = getattr(getattr(manager, "conversation", None), "session", None)
    if scope is not None:
        if (
            scope.session_id
            and scope.conversation_id
            and scope.session_id != scope.conversation_id
        ):
            raise ValueError("Conflicting conversation identifiers")
        session_id = scope.session_id or scope.conversation_id
        if not session_id and scope.request_id:
            raise ValueError("No conversation selected for this request")
        agent_id = scope.agent_id or "default"
    else:
        session_id = None
        agent_id = getattr(manager, "current_agent_id", None) or "default"
    return (session_id or getattr(session, "id", None) or "", agent_id)
