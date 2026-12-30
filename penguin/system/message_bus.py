"""Lightweight MessageBus for agent and human routing.

Provides a minimal protocol envelope and a singleton bus for publishing
messages between agents and to UI adapters. Built on top of the existing
EventBus for fan-out while allowing direct handler registration by id.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from penguin.utils.events import EventBus

logger = logging.getLogger(__name__)

__all__ = ["MessageBus", "ProtocolMessage"]


@dataclass
class ProtocolMessage:
    sender: str | None  # agent_id or "human"
    recipient: str | None  # target agent_id or "human" or None (broadcast)
    content: Any
    message_type: str = "message"  # message|action|status|event
    metadata: dict[str, Any] = field(default_factory=dict)
    channel: str | None = None  # Logical room/channel identifier
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    session_id: str | None = None
    message_id: str | None = None


_Handler = Callable[[ProtocolMessage], Awaitable[None] | None]


class MessageBus:
    _instance: MessageBus | None = None

    @classmethod
    def get_instance(cls) -> MessageBus:
        from penguin.core_runtime.isolation import scoped_service

        scoped = scoped_service("message_bus", cls)
        if scoped is not None:
            return scoped
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self._handlers: dict[str, _Handler] = {}
        self._lock = asyncio.Lock()
        self._event_bus = EventBus.get_instance()

    def register_handler(
        self,
        target_id: str,
        handler: _Handler,
        *,
        channel: str | None = None,
    ) -> None:
        """Register a recipient, optionally restricted to one channel."""
        key = self._handler_key(target_id, channel)
        self._handlers[key] = handler

    def unregister_handler(self, target_id: str, *, channel: str | None = None) -> None:
        key = self._handler_key(target_id, channel)
        if key in self._handlers:
            del self._handlers[key]

    async def publish(self, msg: ProtocolMessage) -> None:
        """Notify observers without sending the message into an agent mailbox."""
        await self._event_bus.publish("bus.message", msg.__dict__)

    async def send(
        self, msg: ProtocolMessage, *, raise_on_handler_error: bool = False
    ) -> bool:
        """Acknowledge a completed handler, optionally preserving an uncertain send.

        A missing recipient always returns False. Durable callers can distinguish
        it from a handler that performed work and then lost its acknowledgement.
        """
        logger.debug(
            "MessageBus.send sender=%s recipient=%s",
            msg.sender,
            msg.recipient,
        )

        # Publish to EventBus so UI/Web can observe
        try:
            await self.publish(msg)
        except Exception:
            # Observer failures must not prevent delivery to the intended handler.
            logger.warning("Could not notify message observers")

        # Deliver to specific recipient when registered
        recipient = msg.recipient or "human"
        handler_key = self._handler_key(recipient, msg.channel)
        handler = self._handlers.get(handler_key)
        logger.debug(
            "MessageBus handler lookup key=%s found=%s",
            handler_key,
            handler is not None,
        )

        if handler is None and msg.channel:
            handler = self._handlers.get(self._handler_key(recipient, None))
        if handler is None:
            logger.warning("No MessageBus handler found for recipient '%s'", recipient)
            return False
        try:
            result = handler(msg)
            if inspect.isawaitable(result):
                await result
            return True
        except Exception as e:
            if raise_on_handler_error:
                raise
            logger.error(
                "MessageBus handler error for recipient '%s': %s",
                recipient,
                e,
                exc_info=True,
            )
            return False

    def _handler_key(self, target_id: str, channel: str | None) -> str:
        return f"{target_id}:::{channel or '*'}"
