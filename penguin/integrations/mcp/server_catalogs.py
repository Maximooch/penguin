"""SDK catalog notifications for a live Penguin server.

This module is imported only when creating a server with the optional MCP SDK.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING, Any

from anyio import CancelScope
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import NotificationOptions

from penguin.tools.registry_events import RegistryEvents

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from penguin.integrations.mcp.catalogs import MCPList
    from penguin.integrations.mcp.server import PenguinMCPServer

__all__ = ["CatalogServer"]

logger = logging.getLogger(__name__)


class _Subscriber:
    """One SDK connection. Notify only after the client has seen a list."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.session: Any = None
        self.observed: set[MCPList] = set()
        self.pending: set[MCPList] = set()
        self.task: asyncio.Task[None] | None = None
        self.closed = False

    def changed(self, kind: MCPList) -> None:
        if not self.closed:
            self.loop.call_soon_threadsafe(self._enqueue, kind)

    def _enqueue(self, kind: MCPList) -> None:
        if self.closed or kind not in self.observed:
            return
        self.pending.add(kind)
        if self.task is None or self.task.done():
            self.task = self.loop.create_task(self._send())

    async def _send(self) -> None:
        while self.pending and not self.closed:
            kind = self.pending.pop()
            try:
                send = getattr(self.session, f"send_{kind[:-1]}_list_changed")
                await asyncio.wait_for(send(), timeout=5)
            except Exception as exc:
                logger.warning(
                    "MCP catalog notification failed (%s)", type(exc).__name__
                )

    async def close(self) -> None:
        self.closed = True
        if self.task is not None:
            self.task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(self.task, return_exceptions=True)
        self.session = None


class CatalogServer(FastMCP):
    """Keep FastMCP handlers aligned with visible ToolManager registrations."""

    def __init__(self, owner: PenguinMCPServer, **settings: Any) -> None:
        self._owner = owner
        self._updates: RegistryEvents[MCPList] = RegistryEvents()
        self._managed: dict[str, dict[str, Any]] = {}
        super().__init__(owner.config.name, lifespan=self._lifetime, **settings)
        # FastMCP 1.x uses the same low-level Server for stdio and streamable
        # HTTP. It does not expose notification_options in its constructor.
        sdk = self._mcp_server
        sdk.create_initialization_options = partial(
            sdk.create_initialization_options,
            notification_options=NotificationOptions(
                tools_changed=not settings.get("stateless_http", False),
                resources_changed=owner.config.expose_resources,
                prompts_changed=owner.config.expose_prompts,
            ),
        )
        self._install(owner.list_exposed_tools())

    @asynccontextmanager
    async def _lifetime(self, _server: Any) -> AsyncIterator[_Subscriber]:
        async with AsyncExitStack() as cleanup:
            if any(
                tool.native_handler and tool.name.startswith("penguin_workflow_")
                for tool in self._owner._runtime_tools
            ):
                from penguin.integrations.mcp.server_tools.dynamic import (
                    workflow_lifespan,
                )

                await cleanup.enter_async_context(
                    workflow_lifespan(self._owner.core)(self)
                )
            subscriber = _Subscriber()
            cleanup.push_async_callback(subscriber.close)
            cleanup.callback(self._updates.subscribe(subscriber.changed))
            manager = self._owner.tool_manager
            events = getattr(manager, "registry_events", None)
            if isinstance(events, RegistryEvents):

                def registered(name: str) -> None:
                    if self._owner._is_allowed(
                        name
                    ) and manager.tool_capability_policy.allows(name, name):
                        subscriber.changed("tools")

                cleanup.callback(events.subscribe(registered))
            yield subscriber

    def _observed(self, kind: MCPList) -> None:
        try:
            request = self._mcp_server.request_context
        except LookupError:
            return  # Direct SDK inspection outside a client session.
        subscriber = request.lifespan_context
        if isinstance(subscriber, _Subscriber):
            subscriber.session = request.session
            subscriber.observed.add(kind)

    def _install(self, schemas: list[dict[str, Any]]) -> None:
        desired = {row["name"]: row for row in schemas}
        for name, row in self._managed.items():
            if desired.get(name) != row:
                super().remove_tool(name)
        for name, row in desired.items():
            if self._managed.get(name) != row:
                super().add_tool(
                    self._owner._build_tool_handler(row),
                    name=name,
                    description=row.get("description") or "Penguin tool",
                    structured_output=False,
                )
        self._managed = desired

    async def list_tools(self) -> list[Any]:
        """Reconcile only Penguin-managed handlers when a host asks for tools."""
        self._observed("tools")
        self._install(self._owner.list_exposed_tools())
        return await super().list_tools()

    async def list_resources(self) -> list[Any]:
        """Subscribe this connection to resource list updates."""
        self._observed("resources")
        return await super().list_resources()

    async def list_resource_templates(self) -> list[Any]:
        """Resource template changes share the resource invalidation signal."""
        self._observed("resources")
        return await super().list_resource_templates()

    async def list_prompts(self) -> list[Any]:
        """Subscribe this connection to prompt list updates."""
        self._observed("prompts")
        return await super().list_prompts()

    def add_resource(self, resource: Any) -> None:
        """Announce newly registered static resources."""
        if not self._owner.config.expose_resources:
            raise ValueError("MCP resources are disabled")
        super().add_resource(resource)
        self._updates.publish("resources")

    def resource(self, uri: str, **kwargs: Any) -> Callable[..., Any]:
        """The SDK registers templates separately from static resources."""
        if not self._owner.config.expose_resources:
            raise ValueError("MCP resources are disabled")
        register = super().resource(uri, **kwargs)

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            result = register(fn)
            if "{" in uri:
                self._updates.publish("resources")
            return result

        return decorator

    def add_prompt(self, prompt: Any) -> None:
        """Announce newly registered prompt templates."""
        if not self._owner.config.expose_prompts:
            raise ValueError("MCP prompts are disabled")
        super().add_prompt(prompt)
        self._updates.publish("prompts")
