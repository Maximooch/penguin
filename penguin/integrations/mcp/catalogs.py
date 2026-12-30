"""Bounded MCP listing and server-local catalog invalidation signals."""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "LIST_METHODS",
    "MCPChange",
    "MCPChangeFeed",
    "MCPList",
    "collect_catalog",
    "install_listeners",
]

logger = logging.getLogger(__name__)

MCPList = Literal["tools", "resources", "prompts"]
_LISTS: tuple[MCPList, ...] = ("tools", "resources", "prompts")
LIST_METHODS = {f"notifications/{kind}/list_changed": kind for kind in _LISTS}
_MAX_PAGES = 100
_MAX_ITEMS = 10_000


@dataclass(frozen=True, slots=True)
class MCPChange:
    """A catalog revision carries no entries or transport details."""

    server: str
    kind: MCPList
    revision: int

    def event(self) -> dict[str, Any]:
        """Project a live OpenCode event with a small fixed vocabulary."""
        return {
            "type": f"mcp.{self.kind}.changed",
            "properties": {"server": self.server, "revision": self.revision},
        }


class MCPChangeFeed:
    """Notify subscribers on one provider. Publishers can run on the SDK thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listeners: dict[object, Callable[[MCPChange], None]] = {}

    def subscribe(self, listener: Callable[[MCPChange], None]) -> Callable[[], None]:
        """Return an idempotent unsubscribe function without starting discovery."""
        key = object()
        with self._lock:
            self._listeners[key] = listener

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.pop(key, None)

        return unsubscribe

    def publish(self, change: MCPChange) -> None:
        """An individual broken consumer cannot interrupt the MCP receive loop."""
        with self._lock:
            listeners = tuple(self._listeners.values())
        for listener in listeners:
            try:
                listener(change)
            except Exception as exc:
                logger.warning("MCP change listener failed (%s)", type(exc).__name__)


def install_listeners(session: Any, notify: Callable[[MCPList], None]) -> None:
    """Also support clients which expose per-list callback attributes."""

    def callback(kind: MCPList) -> Callable[..., None]:
        def changed(*_args: Any, **_kwargs: Any) -> None:
            notify(kind)

        return changed

    for kind in _LISTS:
        for name in (
            f"on_{kind[:-1]}_list_changed",
            f"on_{kind}_list_changed",
            f"{kind}_list_changed_callback",
        ):
            if hasattr(session, name):
                try:
                    setattr(session, name, callback(kind))
                except (AttributeError, TypeError):
                    logger.debug("MCP notification attribute %s is read-only", name)


async def collect_catalog(session: Any, kind: MCPList, timeout: float) -> list[Any]:
    """Fetch all pages under a single deadline, or return no partial result."""
    if kind not in _LISTS:
        raise ValueError("Unsupported MCP catalog")
    fetch = getattr(session, f"list_{kind}")

    async def pages() -> list[Any]:
        rows: list[Any] = []
        cursors: set[str] = set()
        cursor = None
        for _ in range(_MAX_PAGES):
            response = await fetch() if cursor is None else await fetch(cursor=cursor)
            for item in getattr(response, kind, ()) or ():
                if len(rows) >= _MAX_ITEMS:
                    raise ValueError("MCP catalog exceeds item limit")
                rows.append(item)
            cursor = getattr(response, "nextCursor", None)
            if cursor is None:
                return rows
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError("Invalid MCP catalog cursor")
            cursors.add(cursor)
        raise ValueError("MCP catalog exceeds page limit")

    return await asyncio.wait_for(pages(), timeout=timeout)
