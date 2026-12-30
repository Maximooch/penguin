from __future__ import annotations

"""Lightweight MessageBus for agent/human routing (Phase 3).

Provides a minimal protocol envelope and a singleton bus for publishing
messages between agents and to UI adapters. Built on top of the existing
EventBus for fan-out while allowing direct handler registration by id.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Optional
import asyncio
import inspect
import logging

from penguin.utils.events import EventBus

logger = logging.getLogger(__name__)

__all__ = ["MessageBus", "ProtocolMessage"]


@dataclass
class ProtocolMessage:
    sender: Optional[str]  # agent_id or "human"
    recipient: Optional[str]  # target agent_id or "human" or None (broadcast)
    content: Any
    message_type: str = "message"  # message|action|status|event
    metadata: Dict[str, Any] = field(default_factory=dict)
    channel: Optional[str] = None  # Logical room/channel identifier
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    session_id: Optional[str] = None
    message_id: Optional[str] = None


class MessageBus:
    _instance: Optional["MessageBus"] = None

    @classmethod
    def get_instance(cls) -> "MessageBus":
        from penguin.core_runtime.isolation import scoped_service
        scoped = scoped_service("message_bus", cls)
        if scoped is not None:
            return scoped
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self._handlers: Dict[str, Callable[[ProtocolMessage], Awaitable[None]] | Callable[[ProtocolMessage], None]] = {}
        self._lock = asyncio.Lock()
        self._event_bus = EventBus.get_instance()

    def register_handler(
        self,
        target_id: str,
        handler: Callable[[ProtocolMessage], Awaitable[None]] | Callable[[ProtocolMessage], None],
        *,
        channel: Optional[str] = None,
    ) -> None:
        """Register a handler for messages addressed to `target_id` within an optional channel."""
        key = self._handler_key(target_id, channel)
        self._handlers[key] = handler

    def unregister_handler(self, target_id: str, *, channel: Optional[str] = None) -> None:
        key = self._handler_key(target_id, channel)
        if key in self._handlers:
            del self._handlers[key]

    async def publish(self, msg: ProtocolMessage) -> None:
        """Notify observers without sending the message into an agent mailbox."""
        await self._event_bus.publish("bus.message", msg.__dict__)

    async def send(self, msg: ProtocolMessage) -> bool:
        """Dispatch a message and return whether a recipient handled it."""
        logger.debug(
            "MessageBus.send sender=%s recipient=%s",
            msg.sender,
            msg.recipient,
        )

        # Publish to EventBus so UI/Web can observe
        try:
            await self.publish(msg)
        except Exception:
            # EventBus is best-effort
            pass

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
            logger.error(
                "MessageBus handler error for recipient '%s': %s",
                recipient,
                e,
                exc_info=True,
            )
            return False

    def _handler_key(self, target_id: str, channel: Optional[str]) -> str:
        return f"{target_id}:::{channel or '*'}"
