"""Offline MCP catalog invalidation using fake sessions and SDK memory streams."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.integrations.mcp import manager as mcp
from penguin.integrations.mcp.catalogs import MCPChange, MCPChangeFeed, collect_catalog
from penguin.integrations.mcp.config import MCPServerConfig
from penguin.integrations.mcp.manager import MCPClientManager
from penguin.tools.providers.mcp import MCPToolProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator


class _Session:
    def __init__(self) -> None:
        self.on_tools_list_changed: Callable[[], None] = lambda: None
        self.on_resource_list_changed: Callable[[], None] = lambda: None
        self.prompts_list_changed_callback: Callable[[], None] = lambda: None
        self.calls: Counter[str] = Counter()
        self.change_on_list = False
        self.disconnect = False

    async def list_tools(self, cursor: str | None = None) -> Any:
        self.calls["tools"] += 1
        if cursor is None:
            return SimpleNamespace(
                tools=[SimpleNamespace(name="first")], nextCursor="2"
            )
        assert cursor == "2"
        return SimpleNamespace(tools=[SimpleNamespace(name="second")])

    async def list_resources(self) -> Any:
        self.calls["resources"] += 1
        if self.change_on_list:
            self.change_on_list = False
            self.on_resource_list_changed()
        return SimpleNamespace(resources=["private resource"])

    async def list_prompts(self) -> Any:
        self.calls["prompts"] += 1
        if self.disconnect:
            raise ConnectionError("private transport details")
        return SimpleNamespace(prompts=["private prompt"])


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[MCPToolProvider]:
    monkeypatch.setattr(mcp, "HAS_MCP_SDK", True)
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    config = {
        "transport": "streamable_http",
        "url": "https://private.invalid/mcp",
        "http_headers": {"Authorization": "private token"},
    }
    provider = MCPToolProvider({"mcp": {"servers": {"example": config}}})

    async def connect(*_args: Any) -> _Session:
        return _Session()

    monkeypatch.setattr(provider.manager, "_open_session", connect)
    try:
        yield provider
    finally:
        provider.close()


def test_lists_are_independent_and_demand_driven(host: MCPToolProvider) -> None:
    updates: list[MCPChange] = []
    unsubscribe = host.changes.subscribe(updates.append)
    assert not host.status()["discovered"]
    manager = host.manager
    assert len(host.get_tool_schemas()) == 2
    session = manager._states["example"].session
    assert session.calls == {"tools": 2}
    for _ in range(2):
        assert manager.list_resources_sync("example") == ["private resource"]
        assert manager.list_prompts_sync("example") == ["private prompt"]
    assert session.calls == {"tools": 2, "resources": 1, "prompts": 1}
    session.on_resource_list_changed()
    assert not host.status()["servers"]["example"]["list_changed"]
    assert len(host.get_tool_schemas()) == 2
    assert manager.list_prompts_sync("example") == ["private prompt"]
    status = host.status()
    assert "private" not in str((status, updates))
    assert status["servers"]["example"]["catalogs"] == {
        "resources": {"revision": 1, "count": None},
        "prompts": {"revision": 0, "count": 1},
        "tools": {"revision": 0, "count": 2},
    }
    session.change_on_list = True
    manager.list_resources_sync("example")
    manager.list_resources_sync("example")
    session.prompts_list_changed_callback()
    session.on_tools_list_changed()
    assert session.calls == {"tools": 2, "resources": 3, "prompts": 1}
    assert updates == [
        MCPChange("example", "resources", 1),
        MCPChange("example", "resources", 2),
        MCPChange("example", "prompts", 1),
        MCPChange("example", "tools", 1),
    ]
    manager.list_prompts_sync("example")
    assert session.calls == {"tools": 2, "resources": 3, "prompts": 2}
    host.get_tool_schemas()
    assert session.calls["tools"] == 4
    unsubscribe()
    unsubscribe()
    session.on_tools_list_changed()
    assert len(updates) == 4


def test_reconnect_detaches_old_listeners_and_drops_catalogs(
    host: MCPToolProvider,
) -> None:
    manager = host.manager
    manager.list_resources_sync("example")
    old = manager._states["example"].session
    host.reconnect("example")
    stale = []
    host.changes.subscribe(stale.append)
    old.on_resource_list_changed()
    old.prompts_list_changed_callback()
    assert not stale
    assert host.status()["servers"]["example"]["catalogs"]["resources"]["count"] is None
    manager.list_resources_sync("example")
    assert manager._states["example"].session.calls["resources"] == 1


def test_failure_is_redacted_and_backoff_applies_to_all_lists(
    host: MCPToolProvider, caplog: pytest.LogCaptureFixture
) -> None:
    manager = host.manager
    manager.list_resources_sync("example")
    manager._states["example"].session.disconnect = True
    with pytest.raises(ConnectionError):
        manager.list_prompts_sync("example")
    with pytest.raises(RuntimeError, match="unavailable"):
        manager.list_resources_sync("example")
    status = host.status()
    assert "private" not in str(status) + caplog.text
    assert status["servers"]["example"]["error"] == "ConnectionError"
    assert not status["tool_count"]


def test_failed_observer_cannot_interrupt_delivery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    feed = MCPChangeFeed()
    events: list[MCPChange] = []

    def fail(_event: MCPChange) -> None:
        raise ValueError("private error")

    feed.subscribe(fail)
    feed.subscribe(events.append)
    change = MCPChange("example", "tools", 1)
    feed.publish(change)
    assert events == [change]
    assert "private" not in caplog.text


@pytest.mark.asyncio
async def test_circular_pagination_fails_without_a_partial_result() -> None:
    async def list_prompts(cursor: str | None = None) -> Any:
        return SimpleNamespace(prompts=["one"], nextCursor="cycle")

    session = SimpleNamespace(list_prompts=list_prompts)
    with pytest.raises(ValueError, match="cursor"):
        await collect_catalog(session, "prompts", 1.0)


@pytest.mark.asyncio
async def test_all_notifications_traverse_the_sdk_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory = pytest.importorskip("mcp.shared.memory")
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("temporary")

    @server.tool()
    async def signal() -> str:
        session = server.get_context().session
        await session.send_tool_list_changed()
        await session.send_resource_list_changed()
        await session.send_prompt_list_changed()
        return "ok"

    @asynccontextmanager
    async def streams(_params: Any) -> AsyncIterator[Any]:
        async with memory.create_client_server_memory_streams() as (client, peer):
            sdk = server._mcp_server
            running = asyncio.create_task(
                sdk.run(*peer, sdk.create_initialization_options())
            )
            try:
                yield client
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

    monkeypatch.setattr(mcp, "stdio_client", streams)
    manager = MCPClientManager([MCPServerConfig(name="local", command="never-run")])
    events: list[MCPChange] = []
    manager.changes.subscribe(events.append)
    try:
        (tool,) = await manager.discover()
        await manager.call_tool(tool.public_name, {})
        assert events == [
            MCPChange("local", "tools", 1),
            MCPChange("local", "resources", 1),
            MCPChange("local", "prompts", 1),
        ]
        assert manager.status()["servers"]["local"]["list_changed"]
    finally:
        await manager.close()
