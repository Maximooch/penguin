"""Thread-safe, synchronous change signals for dynamic tool registries."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Generic, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["RegistryEvents"]

logger = logging.getLogger(__name__)
_Change = TypeVar("_Change")


class RegistryEvents(Generic[_Change]):
    """Observers run on the publishing thread and can safely unsubscribe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listeners: dict[object, Callable[[_Change], None]] = {}

    def subscribe(self, listener: Callable[[_Change], None]) -> Callable[[], None]:
        """Return an idempotent unsubscribe function."""
        key = object()
        with self._lock:
            self._listeners[key] = listener

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.pop(key, None)

        return unsubscribe

    def publish(self, change: _Change) -> None:
        """An individual broken consumer cannot interrupt registration."""
        with self._lock:
            listeners = tuple(self._listeners.values())
        for listener in listeners:
            try:
                listener(change)
            except Exception as exc:
                logger.warning(
                    "Registry change listener failed (%s)", type(exc).__name__
                )
