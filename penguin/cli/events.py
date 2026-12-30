"""
Unified Event System for Penguin CLI

This module provides a centralized event bus for all UI updates, eliminating
duplication between cli.py, ui.py, interface.py, and core.py.

Key Features:
- Single StreamingManager for all streaming state
- Type-safe event definitions
- Async event delivery with proper error handling
- Deduplication of events within time windows
"""

import hashlib
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from threading import RLock
from typing import Any, Optional

__all__ = [
    "AsyncEventHandler",
    "EventBus",
    "EventHandler",
    "EventType",
    "StreamingState",
    "get_event_bus",
]

logger = logging.getLogger(__name__)

# Type alias for event handlers
EventHandler = Callable[[str, dict[str, Any]], Awaitable[None] | None]
AsyncEventHandler = Callable[[str, dict[str, Any]], Awaitable[None]]


class EventType(Enum):
    """Standard event types for UI updates"""

    # Streaming events
    STREAM_START = "stream_start"
    STREAM_CHUNK = "stream_chunk"
    STREAM_END = "stream_end"

    # Message events
    MESSAGE = "message"
    MESSAGE_UPDATE = "message_update"

    # Token events
    TOKEN_UPDATE = "token_update"

    # Status events
    STATUS = "status"
    PROGRESS = "progress"

    # Action/Tool events
    ACTION = "action"
    ACTION_RESULT = "action_result"
    TOOL = "tool"  # Tool events for chronological timeline display
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"

    # Error events
    ERROR = "error"
    WARNING = "warning"

    # Human interaction events
    HUMAN_MESSAGE = "human_message"
    HUMAN_PROMPT = "human_prompt"


@dataclass
class StreamingState:
    """Centralized streaming state management"""

    active: bool = False
    stream_id: str | None = None
    content: str = ""
    reasoning_content: str = ""
    message_type: str | None = None
    role: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    started_at: datetime | None = None
    last_update: datetime | None = None
    chunks_received: int = 0
    error: str | None = None

    def reset(self) -> None:
        """Reset streaming state for new stream"""
        self.active = False
        self.stream_id = None
        self.content = ""
        self.reasoning_content = ""
        self.message_type = None
        self.role = None
        self.metadata = {}
        self.started_at = None
        self.last_update = None
        self.chunks_received = 0
        self.error = None


class EventBus:
    """
    Centralized event bus for all UI updates.

    Replaces duplicate event handling in:
    - PenguinCore.emit_ui_event()
    - PenguinCLI streaming callbacks
    - CLIRenderer.handle_event()
    - PenguinInterface callbacks
    """

    _instance: Optional["EventBus"] = None
    _instance_lock = RLock()

    def __init__(self) -> None:
        self._lock = RLock()
        self.subscribers: dict[str, list[EventHandler]] = {}
        self.event_types: set[str] = {e.value for e in EventType}

        # Event deduplication
        self._dedup_window = 0.05  # 50ms window
        self._recent_events: list[tuple[str, str, float]] = []
        self._max_recent = 50

        logger.debug("EventBus initialized")

    @classmethod
    async def get_instance(cls) -> "EventBus":
        """Get the same instance as synchronous setup, without loop-bound locks."""
        return cls.get_sync()

    @classmethod
    def get_sync(cls) -> "EventBus":
        """Get the runtime's CLI bus or the process-wide default."""
        from penguin.core_runtime.isolation import scoped_service

        scoped = scoped_service("cli_event_bus", cls)
        if scoped is not None:
            return scoped
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def subscribe(self, event_type: str, handler: EventHandler) -> None:
        """Register a handler once for subsequent publications."""
        with self._lock:
            self.event_types.add(event_type)
            handlers = self.subscribers.setdefault(event_type, [])
            if handler not in handlers:
                handlers.append(handler)

    def unsubscribe(self, event_type: str, handler: EventHandler) -> None:
        """Remove a handler without changing an in-flight snapshot."""
        with self._lock:
            handlers = self.subscribers.get(event_type)
            if handlers and handler in handlers:
                handlers.remove(handler)

    async def emit(self, event_type: str, data: dict[str, Any]) -> None:
        """Snapshot handlers before delivery and keep UI callbacks on the loop."""
        with self._lock:
            self.event_types.add(event_type)
            if self._is_duplicate(event_type, data):
                return
            handlers = tuple(self.subscribers.get(event_type, ()))
        for handler in handlers:
            try:
                result = handler(event_type, data)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("Error in event handler for %s", event_type)

    def _is_duplicate(self, event_type: str, data: dict[str, Any]) -> bool:
        """Check if event is duplicate within dedup window"""
        # Don't deduplicate streaming or token events
        if event_type in [
            EventType.STREAM_CHUNK.value,
            EventType.TOKEN_UPDATE.value,
            "action",
            "action_result",
            "agent.lifecycle",
            "file_edit",
            "opencode_event",
        ]:
            return False

        # Create hash of event
        # Events without ``content`` (status, tool, error) are identified by
        # their whole payload; otherwise a tool "end" looks like its "start".
        if "content" in data:
            content = data.get("content", "")
        else:
            content = json.dumps(data, sort_keys=True, default=str)
        event_hash = hashlib.md5(f"{event_type}:{content}".encode()).hexdigest()
        current_time = time.monotonic()

        # Clean old events
        self._recent_events = [
            (t, h, ts)
            for t, h, ts in self._recent_events
            if current_time - ts < self._dedup_window
        ]

        # Check for duplicate
        for recent_type, recent_hash, _ in self._recent_events:
            if recent_type == event_type and recent_hash == event_hash:
                return True

        # Add to recent events
        self._recent_events.append((event_type, event_hash, current_time))
        if len(self._recent_events) > self._max_recent:
            self._recent_events = self._recent_events[-self._max_recent :]

        return False

    async def emit_message(
        self,
        role: str,
        content: str,
        category: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Convenience method for emitting message events"""
        await self.emit(
            EventType.MESSAGE.value,
            {
                "role": role,
                "content": content,
                "category": category or "DIALOG",
                "metadata": metadata or {},
                "timestamp": datetime.now().isoformat(),
            },
        )

    async def emit_token_update(self, usage_data: dict[str, Any]) -> None:
        """Convenience method for token updates"""
        await self.emit(EventType.TOKEN_UPDATE.value, usage_data)

    async def emit_error(self, error: str, details: str | None = None) -> None:
        """Convenience method for error events"""
        await self.emit(
            EventType.ERROR.value,
            {
                "message": error,
                "details": details,
                "timestamp": datetime.now().isoformat(),
            },
        )

    async def emit_status(
        self, status: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Convenience method for status updates"""
        await self.emit(
            EventType.STATUS.value,
            {
                "status": status,
                "metadata": metadata or {},
                "timestamp": datetime.now().isoformat(),
            },
        )

    def reset(self) -> None:
        """Reset all state (useful for tests)"""
        with self._lock:
            self._recent_events.clear()


# Singleton instance getter for backward compatibility
def get_event_bus() -> EventBus:
    """Get the singleton EventBus instance"""
    return EventBus.get_sync()
