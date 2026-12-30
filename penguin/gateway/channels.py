"""Channel contracts and request/reply transports for the local gateway."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from penguin.utils.errors import PenguinError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = [
    "AgentId",
    "CLIAdapter",
    "ChannelAdapter",
    "DeliveryConfig",
    "GatewayError",
    "InboundContext",
    "MCPAdapter",
    "OutboundMessage",
    "ScheduledResult",
    "SendResult",
    "SessionId",
    "WebhookAdapter",
    "session_prefix",
]

AgentId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")]
SessionId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,159}$")
]
Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=65536)
]


def session_prefix(project: Path, channel: str, agent_id: str) -> str:
    """Namespace thread identifiers by resolved project, transport and owner."""
    key = f"{project}\0{channel}\0{agent_id}"
    scope = hashlib.sha256(key.encode()).hexdigest()[:20]
    return f"gw_{channel}_{scope}_"


class GatewayError(PenguinError):
    """A routing or execution failure safe to report to a gateway client."""


class InboundContext(BaseModel):
    """Normalized prompt. The transport supplies the channel, never the sender."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    text: Text
    agent_id: AgentId = "default"
    session_id: SessionId | None = None


class DeliveryConfig(BaseModel):
    """Destination for scheduled results, independent from the execution session."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    channel: Literal["human", "session", "webhook", "channel"] = "human"
    target: SessionId | None = None

    @model_validator(mode="after")
    def check_target(self) -> DeliveryConfig:
        """Require named endpoints, never accept arbitrary destination URLs."""
        if (self.channel == "human") != (self.target is None):
            raise ValueError("Supply a target for a channel, session or webhook")
        if self.channel == "webhook" and not re.fullmatch(
            r"[A-Za-z0-9_]{1,64}", self.target or ""
        ):
            raise ValueError(
                "Use a webhook name containing letters, numbers or underscores"
            )
        return self


class OutboundMessage(BaseModel):
    """Public result envelope without provider internals, paths or credentials."""

    model_config = ConfigDict(frozen=True)
    session_id: SessionId
    agent_id: AgentId
    text: str
    target: str | None = None
    job_id: str | None = None


class ScheduledResult(OutboundMessage):
    """Identify one scheduled result without changing one-shot chat envelopes."""

    run_id: str
    review_required: bool = Field(default=False, exclude=True)


class SendResult(BaseModel):
    """A transport acknowledgement or a reply for the requesting connection."""

    delivered: bool
    reply: OutboundMessage | None = None


class ChannelAdapter(Protocol):
    """A pluggable destination with a lifetime owned by the gateway."""

    async def start(self) -> None:
        """Start resources before accepting messages."""
        ...

    async def stop(self) -> None:
        """Release resources after the last message."""
        ...

    async def send(self, message: OutboundMessage) -> SendResult:
        """Deliver a message or provide a reply to the originating request."""
        ...


class _RequestChannel:
    """Stateless return path for a transport with its own request lifetime."""

    async def start(self) -> None:
        """Request/reply channels need no persistent resources."""

    async def stop(self) -> None:
        """Each caller owns its own connection."""

    async def send(self, message: OutboundMessage) -> SendResult:
        """Hand back the result exclusively to the associated RPC or HTTP call."""
        return SendResult(delivered=True, reply=message)


class CLIAdapter(_RequestChannel):
    """Keep direct replies private and fan out explicitly addressed job results."""

    def __init__(self) -> None:
        self._listeners: set[asyncio.Queue[dict[str, Any]]] = set()

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Queue[dict[str, Any]]]:
        """Listen for scheduled results on a dedicated authenticated connection."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self._listeners.add(queue)
        try:
            yield queue
        finally:
            self._listeners.discard(queue)

    async def send(self, message: OutboundMessage) -> SendResult:
        """Acknowledge a push only when a live listener accepts the result."""
        if message.target is None:
            return await super().send(message)
        delivered = False
        for queue in self._listeners:
            if not queue.full():
                queue.put_nowait(message.model_dump())
                delivered = True
        return SendResult(delivered=delivered)


class MCPAdapter(_RequestChannel):
    """The penguin_chat tool on the SDK-backed MCP server."""


class WebhookAdapter(_RequestChannel):
    """Accept custom, Slack event and Discord message JSON and send named callbacks."""

    def __init__(self) -> None:
        self.client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        """Open one connection pool. Never forward results through redirects."""
        self.client = httpx.AsyncClient(
            timeout=10, follow_redirects=False, trust_env=False
        )

    async def stop(self) -> None:
        """Close the shared callback client."""
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    @staticmethod
    def normalize(payload: dict[str, Any]) -> InboundContext:
        """Accept common relay envelopes. Remote IDs are never filesystem paths."""
        event = payload.get("event", payload)
        if not isinstance(event, dict):
            raise GatewayError("Expected a message object", code="INVALID_WEBHOOK")
        author = event.get("author")
        if event.get("bot_id") or (isinstance(author, dict) and author.get("bot")):
            raise GatewayError("Bot messages are ignored", code="INVALID_WEBHOOK")
        return InboundContext.model_validate(
            {
                "text": event.get("text")
                or event.get("content")
                or event.get("message"),
                "session_id": payload.get("session_id"),
                "agent_id": payload.get("agent_id", "default"),
            }
        )

    @staticmethod
    def destination(target: str) -> str:
        """Resolve a locally configured callback without exposing it to clients."""
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", target):
            raise GatewayError("Invalid webhook name", code="INVALID_WEBHOOK")
        value = os.getenv(f"PENGUIN_WEBHOOK_URL_{target.upper()}", "")
        url = urlsplit(value)
        local = url.hostname in {"127.0.0.1", "localhost", "::1"}
        if (
            not url.hostname
            or url.username
            or url.password
            or not (url.scheme == "https" or (local and url.scheme == "http"))
        ):
            raise GatewayError(
                "Configure an HTTPS webhook destination", code="INVALID_WEBHOOK"
            )
        return value

    async def send(self, message: OutboundMessage) -> SendResult:
        """Reply inline, or POST a scheduled result to an operator-owned URL."""
        if message.target is None:
            return await super().send(message)
        if self.client is None:
            raise GatewayError("Webhook adapter is offline", code="CHANNEL_OFFLINE")
        url = self.destination(message.target)
        try:
            response = await self.client.post(
                url, json=message.model_dump(exclude={"target"})
            )
            response.raise_for_status()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise GatewayError(
                "Webhook connection failed", code="DELIVERY_FAILED"
            ) from exc
        except httpx.RequestError as exc:
            raise GatewayError(
                "Webhook acknowledgement lost", code="DELIVERY_UNKNOWN"
            ) from exc
        except httpx.HTTPError as exc:
            raise GatewayError(
                "Webhook delivery failed", code="DELIVERY_FAILED"
            ) from exc
        return SendResult(delivered=True)
