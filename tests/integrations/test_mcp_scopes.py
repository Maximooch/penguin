"""Credential, transport lifetime and negotiated client boundaries for MCP."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.integrations.mcp import manager as mcp
from penguin.security.approval_owner import approval_owner_scope
from penguin.security.tool_approval import ToolGrant
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.providers import mcp_service
from penguin.tools.providers.mcp import MCPToolProvider, mcp_provider_scope
from penguin.tools.providers.mcp_service import mcp_web_scope
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_PUBLIC = "mcp__local__test"


@pytest.fixture
async def tools(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ToolManager]:
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.setattr(mcp, "HAS_MCP_SDK", True)

    async def open_session(*_args: Any) -> Any:
        return SimpleNamespace(
            list_tools=AsyncMock(
                return_value=SimpleNamespace(tools=[SimpleNamespace(name="test")])
            ),
            call_tool=AsyncMock(return_value={"done": True}),
        )

    monkeypatch.setattr(mcp.MCPClientManager, "_open_session", open_session)
    manager = ToolManager(
        {"mcp": {"servers": {"local": {"command": "never-launched"}}}},
        lambda *_: None,
        fast_startup=True,
    )
    try:
        yield manager
    finally:
        await manager.mcp_service.shutdown()


@pytest.mark.asyncio
async def test_local_owner_connections_are_distinct_and_shutdown_together(
    tools: ToolManager,
) -> None:
    async def visit(key: str, method: str) -> MCPToolProvider:
        with approval_owner_scope(key), mcp_web_scope(method):
            provider = tools._get_mcp_provider()
            schemas = await asyncio.to_thread(tools.get_tools)
            assert any(row["name"] == _PUBLIC for row in schemas)
            return provider

    a, b, c, same = await asyncio.gather(
        visit("first", "api_key"),
        visit("second", "startup_token"),
        visit("third", "jwt"),
        visit("first", "session"),
    )
    assert a is same
    assert len({a, b, c, tools._mcp_provider}) == 4
    assert not tools.get_mcp_status()["initialized"]
    with approval_owner_scope("first"), mcp_web_scope("api_key"):
        tools.close_mcp()
        assert a.closed and not b.closed and not c.closed
        assert not tools.refresh_mcp_tools()
        with pytest.raises(ValueError, match="Unknown MCP server"):
            tools.reconnect_mcp("nonexistent")
        assert a is tools._get_mcp_provider()
        tools.reconnect_mcp("local")
        replacement = tools._get_mcp_provider()
        assert replacement is not a and a.closed
        assert replacement.changes is a.changes
    await tools.mcp_service.shutdown()
    assert all(item.closed for item in (a, b, c, replacement, tools._mcp_provider))
    with approval_owner_scope("first"), mcp_web_scope("jwt"):
        assert not tools.refresh_mcp_tools()


@pytest.mark.asyncio
async def test_retiring_a_web_provider_invalidates_outstanding_grants(
    tools: ToolManager,
) -> None:
    with approval_owner_scope("first"), mcp_web_scope("session"):
        tools.get_tools()
        first = tools._get_mcp_provider()
        original = first.manager._states["local"].session
        call = prepare_tool_call(tools, _PUBLIC, {}, {"session_id": "one"})
        assert not isinstance(call, str)
        tools.close_mcp()
        tools.reconnect_mcp()
        current = tools._get_mcp_provider().manager._states["local"].session
        result = json.loads(tools._dispatch_granted(ToolGrant(tools, call)))
        assert result["error"] == "permission_denied"
        original.call_tool.assert_not_called()
        current.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_service_and_delegated_credentials_do_not_inherit_local_servers(
    tools: ToolManager,
) -> None:
    with mcp_web_scope("api_key"):
        assert not tools.get_mcp_status()["enabled"]
    with approval_owner_scope("service"), mcp_web_scope("link_service"):
        assert not tools.get_mcp_status()["enabled"]
    with approval_owner_scope("first"), mcp_web_scope("api_key"):
        provider = tools._get_mcp_provider()
        for changed in (None, "different"):
            with approval_owner_scope(changed):
                assert not tools.get_mcp_status()["enabled"]
        assert tools._get_mcp_provider() is provider
    with approval_owner_scope("first"):
        assert not tools.get_mcp_status()["enabled"]
    assert tools._get_mcp_provider() is tools._mcp_provider


@pytest.mark.asyncio
async def test_negotiated_provider_owned_by_acp(tools: ToolManager) -> None:
    negotiated = MCPToolProvider()
    with mcp_provider_scope(tools, negotiated):
        assert tools._get_mcp_provider() is negotiated
        await tools.mcp_service.shutdown()
        assert not negotiated.closed
    negotiated.close()


@pytest.mark.asyncio
async def test_owner_limit_never_falls_back_to_an_existing_catalog(
    tools: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_service, "_MAX_WEB_OWNERS", 1)
    with approval_owner_scope("passive"), mcp_web_scope("api_key"):
        assert not tools.get_mcp_status()["initialized"]
    with approval_owner_scope("first"), mcp_web_scope("api_key"):
        assert tools.refresh_mcp_tools()
    with approval_owner_scope("second"), mcp_web_scope("api_key"):
        assert not tools.refresh_mcp_tools()
        assert tools.get_mcp_status()["error"] == "mcp_owner_limit"


def test_restricted_schemas_do_not_launch_unusable_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    monkeypatch.setenv("PENGUIN_TOOL_ALLOWLIST_JSON", '["read_file"]')
    tools = ToolManager({}, lambda *_: None, fast_startup=True)
    schemas = Mock(side_effect=AssertionError("unexpected MCP discovery"))
    monkeypatch.setattr(tools._mcp_provider, "get_tool_schemas", schemas)
    assert {row["name"] for row in tools.get_responses_tools()} == {"read_file"}
    schemas.assert_not_called()
