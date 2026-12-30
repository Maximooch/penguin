"""Read existing agents, preserve caller identity and deliver routed messages."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException

from penguin.multi.controller import pending_agents
from penguin.web.services.http_errors import operation

if TYPE_CHECKING:
    from penguin.core import PenguinCore
    from penguin.web.schemas.agents import AgentDelegateRequest, MessageEnvelope

__all__ = ["delegate", "history", "roster", "send", "sessions", "validate_agent_id"]

logger = logging.getLogger(__name__)


def validate_agent_id(agent_id: str) -> None:
    """Reject paths and noncanonical agent handles before a manager lookup."""
    if not agent_id or len(agent_id) > 64:
        raise HTTPException(400, detail="agent_id must be 1-64 chars")
    if not re.fullmatch(r"[a-z0-9_-]+", agent_id):
        raise HTTPException(400, detail="agent_id must match ^[a-z0-9_-]+$")


def _existing(core: PenguinCore, agent_id: str) -> Any:
    validate_agent_id(agent_id)
    if agent_id in pending_agents(core):
        raise HTTPException(404, detail="Agent not found")
    try:
        return core.conversation_manager.get_agent_conversation(
            agent_id, create_if_missing=False
        )
    except KeyError as exc:
        raise HTTPException(404, detail="Agent not found") from exc


def roster(core: PenguinCore, *, simple: bool) -> dict[str, Any] | list[Any]:
    """Keep incomplete admissions out of the compact roster."""
    with operation("Agent listing"):
        if not simple:
            return core.get_agent_roster()
        pending = pending_agents(core)
        existing = getattr(core.conversation_manager, "agent_sessions", {}) or {}
        return {
            "agents": [
                {
                    "agent_id": aid,
                    "conversation_id": getattr(conversation.session, "id", None),
                }
                for aid, conversation in existing.items()
                if aid not in pending and hasattr(conversation, "session")
            ]
        }


async def history(
    core: PenguinCore, agent_id: str, *, include_system: bool, limit: int | None
) -> list[Any]:
    """Read an agent's actual conversation without creating one by accident."""
    with operation("Agent history"):
        conversation = _existing(core, agent_id)
        session = getattr(conversation, "session", None)
        if not getattr(session, "id", None):
            return []
        return await asyncio.to_thread(
            core.conversation_manager.history_for_session,
            session,
            include_system=include_system,
            limit=limit,
        )


async def sessions(core: PenguinCore, agent_id: str) -> list[Any]:
    """List only sessions already owned by an admitted agent."""
    with operation("Agent session listing"):
        _existing(core, agent_id)
        store = core.conversation_manager.agent_session_managers.get(agent_id)
        if store is None:
            raise HTTPException(404, detail="Agent not found")
        return await asyncio.to_thread(store.list_sessions, limit=1000, offset=0)


async def delegate(
    core: PenguinCore, agent_id: str, request: AgentDelegateRequest
) -> dict[str, Any]:
    """Log a best-effort delegation event and send to the selected child."""
    validate_agent_id(agent_id)
    if request.content is None:
        raise HTTPException(400, detail="content is required")
    manager = core.conversation_manager
    parent = request.parent or getattr(manager, "current_agent_id", None) or "default"
    metadata = dict(request.metadata or {})
    if request.channel:
        metadata["channel"] = request.channel
    try:
        manager.log_delegation_event(
            delegation_id=uuid4().hex[:8],
            parent_agent_id=str(parent),
            child_agent_id=agent_id,
            event="request_sent",
            message=str(request.content)[:140],
            metadata=metadata,
        )
    except Exception as exc:
        logger.warning("Delegation event unavailable (%s)", type(exc).__name__)
    with operation("Agent delegation"):
        sent = await core.send_to_agent(
            agent_id,
            request.content,
            message_type="message",
            metadata=request.metadata,
            channel=request.channel,
        )
        return {"ok": bool(sent), "delegated_to": agent_id, "parent": parent}


async def send(core: PenguinCore, request: MessageEnvelope) -> dict[str, bool]:
    """Resolve the legacy human aliases before validating an agent target."""
    recipient = (request.recipient or "").strip().lower()
    if not recipient:
        raise HTTPException(400, detail="recipient is required")
    options = {
        "message_type": request.message_type or "message",
        "metadata": request.metadata,
        "channel": request.channel,
    }
    with operation("Message delivery"):
        if recipient in ("human", "user"):
            result = await core.send_to_human(request.content, **options)
        else:
            validate_agent_id(recipient)
            result = await core.send_to_agent(recipient, request.content, **options)
        return {"sent": bool(result)}
