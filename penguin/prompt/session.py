"""Per-core, per-conversation prompt preferences independent of shared clients."""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Any

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context

from .builder import render_prompt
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

    @property
    def default(self) -> PromptSnapshot:
        """Return the installation defaults shared with unconfigured clients."""

        return self._default

    def read(self, key: _Key) -> PromptSnapshot:
        """Return a turn snapshot without allocating an entry for every reader."""

        with self._lock:
            return self._sessions.get((key, approval_owner()), self._default)

    def change(
        self,
        key: _Key,
        *,
        mode: str | None = None,
        style: str | None = None,
        text: str | None = None,
    ) -> PromptSnapshot:
        """Validate an entire change before publishing it to the next turn."""

        with self._lock:
            current = self.read(key)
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
            if style is not None:
                fields["output_style"] = style
            new = PromptSnapshot.create(
                mode or current.mode,
                PromptComposition.model_validate(fields),
                text,
            )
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
