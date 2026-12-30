"""Private live catalog invalidations must not enter the shared replay ledger."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

import penguin.web.sse_events as sse
from penguin.integrations.mcp.catalogs import MCPChange
from penguin.security.approval_owner import approval_owner_scope
from penguin.tools.providers.mcp_service import mcp_web_scope
from penguin.tools.tool_manager import ToolManager
from tests.api.test_sse_and_status_scoping import _parse_sse
from tests.api.test_sse_lag_recovery import _core, _message

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


@pytest.fixture
async def runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    monkeypatch.setattr(sse, "_SSE_QUEUE_MAX_EVENTS", 1)
    monkeypatch.setattr(sse, "_SSE_KEEPALIVE_TIMEOUT_SECONDS", 0.1)
    core = _core(tmp_path)
    core.tool_manager = ToolManager(
        {"mcp": {"servers": {"sample": {"command": "never-started"}}}},
        lambda *_: None,
        fast_startup=True,
    )
    try:
        yield core
    finally:
        await core.tool_manager.mcp_service.shutdown()


async def _stream(core: Any, key: str, method: str) -> tuple[Any, Any]:
    with approval_owner_scope(key), mcp_web_scope(method):
        response = await sse.events_sse(
            session_id="session_one",
            conversation_id=None,
            agent_id=None,
            directory=None,
        )
        provider = core.tool_manager._get_mcp_provider()
    # The response iterator can run outside the authentication middleware.
    stream = response.body_iterator
    assert _parse_sse(await anext(stream))["type"] == "server.connected"
    assert not provider.status()["initialized"]
    return stream, provider.changes


@pytest.mark.asyncio
async def test_private_notifications_are_live_only_and_unsubscribe(
    runtime: Any,
) -> None:
    stream, feed = await _stream(runtime, "one", "api_key")
    other, other_feed = await _stream(runtime, "two", "session")
    assert feed is not other_feed
    try:
        update = MCPChange("sample", "tools", 1)
        waiting = asyncio.create_task(anext(stream))
        await asyncio.to_thread(feed.publish, update)
        frame = await asyncio.wait_for(waiting, 1)
        assert not frame.startswith("id:")
        assert _parse_sse(frame) == {
            "type": "mcp.tools.changed",
            "properties": {"server": "sample", "revision": 1},
        }
        assert (await anext(other)).startswith(": keepalive")
        # A forged signal on the general bus must reach neither live clients
        # nor the shared durable ledger.
        await runtime.event_bus.emit("opencode_event", update.event())
        assert (await anext(stream)).startswith(": keepalive")
        assert (await anext(other)).startswith(": keepalive")
    finally:
        await stream.aclose()
        await other.aclose()
    assert not feed._listeners and not other_feed._listeners
    assert runtime._runtime_event_ledger_v1.newest(limit=10) == []


@pytest.mark.asyncio
async def test_catalog_bursts_coalesce_without_displacing_durable_messages(
    runtime: Any,
) -> None:
    stream, feed = await _stream(runtime, "one", "startup_token")
    try:
        for index in range(1, 1001):
            feed.publish(MCPChange("sample", "resources", index))
        feed.publish(MCPChange("sample", "prompts", 2))
        for number in range(1, 5):
            await runtime.event_bus.emit("opencode_event", _message(number))
        frames = [
            _parse_sse(await asyncio.wait_for(anext(stream), 1)) for _ in range(6)
        ]
        assert frames[:2] == [
            MCPChange("sample", "resources", 1000).event(),
            MCPChange("sample", "prompts", 2).event(),
        ]
        assert [frame["properties"]["id"] for frame in frames[2:]] == [
            f"msg_{i}" for i in range(1, 5)
        ]
    finally:
        await stream.aclose()
    assert len(runtime._runtime_event_ledger_v1.newest(limit=10)) == 4


@pytest.mark.asyncio
async def test_isolated_services_and_anonymous_clients_cannot_subscribe(
    runtime: Any,
) -> None:
    for key, method in (("one", "link_service"), ("two", "unknown")):
        stream, feed = await _stream(runtime, key, method)
        try:
            assert not feed._listeners
        finally:
            await stream.aclose()
    response = await sse.events_sse(
        session_id=None, conversation_id=None, agent_id=None, directory=None
    )
    stream = response.body_iterator
    try:
        await anext(stream)
        assert not runtime.tool_manager._mcp_provider.changes._listeners
    finally:
        await stream.aclose()
