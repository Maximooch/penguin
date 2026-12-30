"""Conversation service helpers for route handlers."""

from __future__ import annotations

from typing import Any

from penguin.core_runtime.conversations import session_payload
from penguin.system.conversation_manager import ConversationManager
from penguin.web.services.session_admission import read_existing_session
from penguin.web.services.session_view import messages_for_session

__all__ = [
    "conversation_history_payload",
    "create_conversation_payload",
    "get_conversation_payload",
    "list_conversations_payload",
    "session_messages_payload",
]


def list_conversations_payload(core: Any) -> dict[str, Any]:
    """Build response payload for conversation listing."""
    conversations = core.list_conversations()
    return {"conversations": conversations}


def get_conversation_payload(core: Any, conversation_id: str) -> dict[str, Any]:
    """Build response payload for a single conversation."""
    return session_payload(read_existing_session(core, conversation_id, any_agent=True))


def session_messages_payload(
    core: Any, session_id: str, *, limit: int | None
) -> list[dict[str, Any]]:
    """Project a validated OpenCode history without reviving a missing session."""
    session = read_existing_session(core, session_id, any_agent=True)
    return messages_for_session(core, session, limit=limit)


def conversation_history_payload(
    core: Any,
    conversation_id: str,
    *,
    include_system: bool,
    limit: int | None,
    agent_id: str | None,
    channel: str | None,
    message_type: str | None,
) -> dict[str, Any]:
    """Read one native snapshot, preserving the legacy filter order."""
    session = read_existing_session(core, conversation_id, any_agent=True)
    history = ConversationManager.history_for_session(
        session, include_system=include_system, limit=limit
    )
    return {
        "conversation_id": conversation_id,
        "messages": [
            item
            for item in history
            if (not agent_id or item.get("agent_id") == agent_id)
            and (not channel or (item.get("metadata") or {}).get("channel") == channel)
            and (not message_type or item.get("message_type") == message_type)
        ],
    }


def create_conversation_payload(core: Any) -> dict[str, str]:
    """Build response payload for conversation creation."""
    conversation_id = core.create_conversation()
    return {"conversation_id": conversation_id}
