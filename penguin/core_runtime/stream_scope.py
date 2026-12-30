"""Immutable stream identity shared by callbacks, persistence and cancellation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["StreamScope", "resolve_stream_scope"]


def _identifier(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True)
class StreamScope:
    """A buffer key and the logical IDs that belong on every event from it."""

    agent_id: str
    session_id: str | None
    conversation_id: str | None

    @property
    def key(self) -> str:
        """Keep legacy agent-only keys for callers without a session."""
        if self.session_id:
            return f"{self.session_id}:{self.agent_id}"
        return self.agent_id

    def stamp(self, data: dict[str, Any]) -> None:
        """Replace the manager's internal key with public event identifiers."""
        data["agent_id"] = self.agent_id
        data["session_id"] = self.session_id or "unknown"
        data["conversation_id"] = self.conversation_id or "unknown"


def resolve_stream_scope(
    *,
    conversation_manager: Any = None,
    execution_context: Any = None,
    agent_id: str | None = None,
    session_id: str | None = None,
    conversation_id: str | None = None,
    stream_scope_id: str | None = None,
    fallback_session_id: str | None = None,
) -> StreamScope:
    """Resolve identity once at admission and honor it on late callbacks.

    Explicit callback identifiers travel together. An execution context may
    supply identity only when no session or key was bound. Only callers
    admitting new work may opt into using the active conversation as fallback.
    """
    agent = _identifier(agent_id)
    session = _identifier(session_id)
    conversation = _identifier(conversation_id)
    key = _identifier(stream_scope_id)
    if key:
        # The key is also accepted on its own by legacy abort/finalize calls.
        # An explicit session avoids splitting a session id containing ':'.
        if not session and key == agent:
            key_session, key_agent = "", agent
        elif session and key.startswith(f"{session}:"):
            key_session, key_agent = session, key[len(session) + 1 :]
        else:
            key_session, _, key_agent = key.rpartition(":")
        if (
            not _identifier(key_agent)
            or (agent and agent != key_agent)
            or (session and session != key_session)
        ):
            raise ValueError("Conflicting stream identifiers")
        agent = key_agent
        session = key_session or None
    elif not session and not conversation:
        session = _identifier(getattr(execution_context, "session_id", None))
        conversation = _identifier(getattr(execution_context, "conversation_id", None))
        session = session or conversation or _identifier(fallback_session_id)

    agent = (
        agent
        or _identifier(getattr(execution_context, "agent_id", None))
        or _identifier(getattr(conversation_manager, "current_agent_id", None))
        or "default"
    )
    session = session or conversation
    return StreamScope(agent, session, conversation or session)
