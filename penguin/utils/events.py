"""Priority-ordered, weakly subscribed events for Penguin services."""

from __future__ import annotations

import inspect
import logging
import weakref
from collections import defaultdict
from collections.abc import Awaitable, Callable
from enum import Enum, auto
from threading import RLock
from typing import Any, ClassVar, TypeVar

__all__ = ["EventBus", "EventHandler", "EventPriority", "TaskEvent"]

logger = logging.getLogger(__name__)

T = TypeVar("T")
EventHandler = Callable[[T], Awaitable[None] | None]


class EventPriority(Enum):
    """Invoke higher priorities first, preserving registration order within each."""

    HIGH = auto()
    NORMAL = auto()
    LOW = auto()


class EventBus:
    """Resolve a complete snapshot per publication and run handlers outside locks.

    New subscriptions and removals apply to subsequent publications, including
    a nested publication from inside a handler. Distinct publications can run
    concurrently. Subscribers own any synchronization their own work requires.
    """

    _instance: ClassVar[EventBus | None] = None
    _instance_lock = RLock()

    @classmethod
    def get_instance(cls) -> EventBus:
        """Get the event bus for the current runtime or the process fallback."""
        from penguin.core_runtime.isolation import scoped_service

        scoped = scoped_service("system_event_bus", cls)
        if scoped is not None:
            return scoped
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self) -> None:
        self._handlers: dict[str, dict[EventPriority, list[weakref.ReferenceType]]] = (
            defaultdict(lambda: {priority: [] for priority in EventPriority})
        )
        self._lock = RLock()

    def subscribe(
        self,
        event_type: str,
        handler: EventHandler[T],
        priority: EventPriority = EventPriority.NORMAL,
    ) -> None:
        """Register a weak reference that follows the owner of a bound method."""
        ref = (
            weakref.WeakMethod(handler)
            if inspect.ismethod(handler)
            else weakref.ref(handler)
        )
        with self._lock:
            self._handlers[event_type][priority].append(ref)

    def unsubscribe(self, event_type: str, handler: EventHandler[T]) -> None:
        """Remove the matching callback at every priority."""
        with self._lock:
            groups = self._handlers.get(event_type)
            if groups is None:
                return
            for priority, refs in groups.items():
                groups[priority] = [
                    ref
                    for ref in refs
                    if (callback := ref()) is not None and callback != handler
                ]
            if not any(groups.values()):
                del self._handlers[event_type]

    def _snapshot(self, event_type: str) -> list[EventHandler[Any]]:
        handlers = []
        with self._lock:
            groups = self._handlers.get(event_type)
            if groups is None:
                return []
            for priority in EventPriority:
                live = []
                for ref in groups[priority]:
                    handler = ref()
                    if handler is not None:
                        live.append(ref)
                        handlers.append(handler)
                groups[priority] = live
            if not handlers:
                del self._handlers[event_type]
        return handlers

    async def publish(self, event_type: str, data: T | None = None) -> None:
        """Deliver one snapshot, isolating failures and propagating cancellation."""
        for handler in self._snapshot(event_type):
            try:
                result = handler(data)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("Error in event handler for %s", event_type)

    def clear_all_handlers(self) -> None:
        """Forget live and expired subscriptions for future publications."""
        with self._lock:
            self._handlers.clear()

    def get_subscriber_count(self, event_type: str) -> int:
        """Count only currently live subscriptions."""
        return len(self._snapshot(event_type))


class TaskEvent(Enum):
    """Task-related events published by the system."""

    CREATED = "task_created"  # New task created
    STARTED = "task_started"  # Task execution started
    PROGRESSED = "task_progressed"  # Task made progress
    PAUSED = "task_paused"  # Task execution paused
    RESUMED = "task_resumed"  # Task execution resumed
    COMPLETED = "task_completed"  # Task completed successfully
    FAILED = "task_failed"  # Task execution failed
    BLOCKED = "task_blocked"  # Task blocked by dependencies
    UNBLOCKED = "task_unblocked"  # Task no longer blocked
    NEEDS_INPUT = "task_needs_input"  # Task requires user input
    UPDATED = "task_updated"  # Task details updated
    DELETED = "task_deleted"  # Task deleted
