"""Agent delegation, coordination and messaging request bodies."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

__all__ = [
    "AgentDelegateRequest",
    "AgentPatchRequest",
    "AgentRegister",
    "CoordBroadcast",
    "CoordRRWorkflow",
    "CoordRoleChain",
    "CoordRoleSend",
    "HumanReplyRequest",
    "MessageEnvelope",
    "ToAgentRequest",
    "ToHumanRequest",
]


class AgentRegister(BaseModel):
    role: str


class ToAgentRequest(BaseModel):
    agent_id: str
    content: Any
    message_type: str | None = "message"
    metadata: dict[str, Any] | None = None
    channel: str | None = None


class ToHumanRequest(BaseModel):
    content: Any
    message_type: str | None = "status"
    metadata: dict[str, Any] | None = None
    channel: str | None = None


class HumanReplyRequest(BaseModel):
    agent_id: str
    content: Any
    message_type: str | None = "message"
    metadata: dict[str, Any] | None = None
    channel: str | None = None


class AgentPatchRequest(BaseModel):
    paused: bool | None = None


class AgentDelegateRequest(BaseModel):
    content: Any
    channel: str | None = None
    metadata: dict[str, Any] | None = None
    parent: str | None = None


class MessageEnvelope(BaseModel):
    recipient: str
    content: Any
    message_type: str | None = "message"
    channel: str | None = None
    metadata: dict[str, Any] | None = None


class CoordRoleSend(BaseModel):
    role: str
    content: Any
    message_type: str | None = "message"


class CoordBroadcast(BaseModel):
    roles: list[str]
    content: Any
    message_type: str | None = "message"


class CoordRRWorkflow(BaseModel):
    role: str
    prompts: list[str]


class CoordRoleChain(BaseModel):
    roles: list[str]
    content: Any
