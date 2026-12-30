"""Live-only MCP invalidations delivered to one authenticated SSE subscriber."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import TYPE_CHECKING, Any

from penguin.tools.providers.mcp_service import web_mcp_owner
from penguin.web.services.mcp import visible_mcp_service

if TYPE_CHECKING:
    from penguin.integrations.mcp.catalogs import MCPChange, MCPChangeFeed

__all__ = ["MCP_EVENTS", "CatalogSubscription", "caller_feed"]

logger = logging.getLogger(__name__)

MCP_EVENTS = frozenset(
    {"mcp.tools.changed", "mcp.resources.changed", "mcp.prompts.changed"}
)


def caller_feed(core: Any) -> MCPChangeFeed | None:
    """Capture the verified connection before returning the streaming response."""
    if not web_mcp_owner():
        return None
    service = visible_mcp_service(core)
    if service is None:
        return None
    try:
        provider = service.provider()
        return provider.changes if provider.enabled else None
    except ValueError:
        logger.warning("MCP catalog notifications unavailable. Check MCP settings.")
        return None


class CatalogSubscription:
    """Coalesce repeated changes independently of the durable delivery queue.

    The MCP actor thread never touches asyncio objects directly. A subscriber
    buffers at most one revision per configured server and catalog type.
    """

    def __init__(self, feed: MCPChangeFeed) -> None:
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], MCPChange] = {}
        self._closed = False
        self.ready = asyncio.Event()
        self._unsubscribe = feed.subscribe(self._changed)

    def _changed(self, update: MCPChange) -> None:
        with self._lock:
            if self._closed:
                return
            start = not self._pending
            self._pending[update.server, update.kind] = update
            if start:
                self._loop.call_soon_threadsafe(self.ready.set)

    def take(self) -> list[dict[str, Any]]:
        """Drain revisions from the SSE loop without assigning a replay cursor."""
        with self._lock:
            pending, self._pending = self._pending, {}
        return [item.event() for item in pending.values()]

    def close(self) -> None:
        """Release the subscriber even if the caller disconnects during replay."""
        with self._lock:
            self._closed = True
            self._pending.clear()
        self._unsubscribe()
