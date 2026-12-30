"""Bind a frozen system prompt to one authenticated provider call and its retries."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context

from .runtime import RuntimeEnvelope
from .session import prompt_sessions

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.system.state import Session

__all__ = ["RequestPrompt", "activate_request_prompt", "request_system_prompt"]


@dataclass(frozen=True)
class RequestPrompt:
    """A single turn can make many calls, all sharing this detached snapshot."""

    session_id: str = field(repr=False)
    agent_id: str = field(repr=False)
    owner: str | None = field(repr=False)
    text: str = field(repr=False)
    runtime: RuntimeEnvelope

    @classmethod
    def capture(
        cls, core: Any, client: Any, model: Any, session_id: str, agent_id: str
    ) -> RequestPrompt | None:
        """Select the resolved session, preserving explicit clients and personas."""

        sessions = prompt_sessions(core)
        if sessions is None:
            return None
        scope = get_current_execution_context()
        if scope is not None and (
            scope.session_id not in (None, session_id)
            or scope.conversation_id not in (None, session_id)
            or scope.agent_id not in (None, agent_id)
        ):
            return None
        snapshot = sessions.read((session_id, agent_id))
        text = snapshot.rendered.text
        explicit = getattr(client, "system_prompt", None)
        if (
            snapshot is sessions.default
            and isinstance(explicit, str)
            and explicit != sessions.default.rendered.text
        ):
            text = explicit
        return cls(
            session_id, agent_id, approval_owner(), text, RuntimeEnvelope.capture(model)
        )

    def project(self, source: Session) -> Session:
        """Filter superseded generated prompts and annotate only a detached user row."""

        from penguin.system.state import MessageCategory

        if source.id != self.session_id or self.owner != approval_owner():
            raise ValueError("Prompt scope does not match conversation")
        messages = [
            row
            for row in source.messages
            if not (
                row.role == "system"
                and row.category is MessageCategory.SYSTEM
                and (row.metadata or {}).get("type") == "system_prompt"
            )
        ]
        for index in range(len(messages) - 1, -1, -1):
            row = messages[index]
            if row.role != "user" or row.category is not MessageCategory.DIALOG:
                continue
            facts = self.runtime.render()
            if isinstance(row.content, str):
                messages[index] = replace(row, content=facts + row.content)
            elif isinstance(row.content, list):
                messages[index] = replace(
                    row, content=[{"type": "text", "text": facts}, *row.content]
                )
            break
        return replace(source, messages=messages)


@dataclass
class _Binding:
    client: Any
    scope: Any
    prompt: RequestPrompt
    active: bool = True


_current: ContextVar[_Binding | None] = ContextVar("request_prompt", default=None)


@contextmanager
def activate_request_prompt(
    client: Any, prompt: RequestPrompt | None
) -> Iterator[None]:
    """Mask parent bindings and invalidate inherited callbacks on exit."""

    binding = (
        _Binding(client, get_current_execution_context(), prompt)
        if prompt is not None
        else None
    )
    token = _current.set(binding)
    try:
        yield
    finally:
        if binding is not None:
            binding.active = False
        _current.reset(token)


def request_system_prompt(client: Any) -> str | None:
    """Keep the original shared prompt outside the exact request and client."""

    binding = _current.get()
    if (
        binding is not None
        and binding.active
        and binding.client is client
        and binding.scope is get_current_execution_context()
        and binding.prompt.owner == approval_owner()
    ):
        return binding.prompt.text
    return getattr(client, "system_prompt", None)
