"""Exercise Penguin's actual SDK registration and list-change negotiation."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest

from penguin.integrations.mcp.server import build_penguin_mcp_server
from penguin.security.permission_engine import Operation
from penguin.security.tool_permissions import TOOL_OPERATION_MAP
from penguin.tools.spec_registry import ToolSpec
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import Iterator

memory = pytest.importorskip("mcp.shared.memory")


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolManager]:
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    tools = ToolManager(
        {"mcp": {"servers": {"upstream": {"command": "never-started"}}}},
        lambda *_: None,
        fast_startup=True,
    )
    schemas = Mock(side_effect=AssertionError("unexpected upstream discovery"))
    monkeypatch.setattr(tools._mcp_provider, "get_tool_schemas", schemas)
    try:
        yield tools
    finally:
        tools.close_mcp()
        schemas.assert_not_called()


def _spec(description: str, name: str = "catalog_check") -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": {}},
        handler=lambda *_: {"message": description},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resources", [True, False])
@pytest.mark.parametrize("prompts", [True, False])
async def test_each_catalog_respects_its_own_visibility(
    manager: ToolManager, resources: bool, prompts: bool
) -> None:
    host = build_penguin_mcp_server(
        manager, expose_resources=resources, expose_prompts=prompts
    ).create_fastmcp()
    capabilities = host._mcp_server.create_initialization_options().capabilities
    assert capabilities.tools.listChanged
    assert capabilities.resources.listChanged is resources
    assert capabilities.prompts.listChanged is prompts
    async with memory.create_connected_server_and_client_session(host) as client:
        assert bool((await client.list_resources()).resources) is resources
        assert (
            bool((await client.list_resource_templates()).resourceTemplates)
            is resources
        )
        assert bool((await client.list_prompts()).prompts) is prompts
        assert any(
            tool.name == "read_file" for tool in (await client.list_tools()).tools
        )


@pytest.mark.asyncio
async def test_registered_tools_refresh_on_demand_for_observing_clients_only(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = build_penguin_mcp_server(manager, allow_tools=["catalog_check"])
    host = server.create_fastmcp()
    messages: asyncio.Queue[str] = asyncio.Queue()
    idle: list[Any] = []

    async def receive(notification: Any) -> None:
        messages.put_nowait(notification.root.method)

    async def other(notification: Any) -> None:
        idle.append(notification)

    async with (
        memory.create_connected_server_and_client_session(
            host, message_handler=receive
        ) as client,
        memory.create_connected_server_and_client_session(
            host, message_handler=other
        ) as passive,
    ):
        assert not (await client.list_tools()).tools
        await passive.list_prompts()
        await asyncio.to_thread(manager.register_tool_spec, _spec("hidden", "secret"))
        await asyncio.to_thread(manager.register_tool_spec, _spec("first"))
        assert (
            await asyncio.wait_for(messages.get(), 2)
            == "notifications/tools/list_changed"
        )
        visible = (await client.list_tools()).tools
        assert [(item.name, item.description) for item in visible] == [
            ("catalog_check", "first")
        ]
        denied = await client.call_tool("catalog_check", {})
        assert json.loads(denied.content[0].text)["error"] == "permission_denied"
        monkeypatch.setitem(
            TOOL_OPERATION_MAP, "catalog_check", [Operation.MEMORY_READ]
        )
        manager.register_tool_spec(_spec("updated"))
        assert (
            await asyncio.wait_for(messages.get(), 2)
            == "notifications/tools/list_changed"
        )
        assert (await client.list_tools()).tools[0].description == "updated"
        result = await client.call_tool("catalog_check", {})
        assert json.loads(result.content[0].text) == {"message": "updated"}
        assert messages.empty()
        assert not idle
    assert not manager.registry_events._listeners


@pytest.mark.asyncio
async def test_dynamic_resources_templates_and_prompts(
    manager: ToolManager,
) -> None:
    host = build_penguin_mcp_server(manager).create_fastmcp()
    inbox: asyncio.Queue[str] = asyncio.Queue()

    async def receive(notification: Any) -> None:
        inbox.put_nowait(notification.root.method)

    async with memory.create_connected_server_and_client_session(
        host, message_handler=receive
    ) as client:
        await client.list_resources()
        await client.list_prompts()

        @host.resource("penguin://audit")
        def audit() -> str:
            return "private body"

        assert (
            await asyncio.wait_for(inbox.get(), 2)
            == "notifications/resources/list_changed"
        )
        assert any(
            row.name == "audit" for row in (await client.list_resources()).resources
        )

        @host.resource("penguin://audit/{entry}")
        def detail(entry: str) -> str:
            return entry

        assert (
            await asyncio.wait_for(inbox.get(), 2)
            == "notifications/resources/list_changed"
        )
        visible = await client.list_resource_templates()
        assert any(row.name == "detail" for row in visible.resourceTemplates)

        @host.prompt()
        def audit_prompt() -> str:
            return "private prompt"

        assert (
            await asyncio.wait_for(inbox.get(), 2)
            == "notifications/prompts/list_changed"
        )
        assert any(
            row.name == "audit_prompt" for row in (await client.list_prompts()).prompts
        )
        assert inbox.empty()
    assert not manager.registry_events._listeners


@pytest.mark.asyncio
async def test_sdk_distinguishes_missing_fields_null_false_and_zero() -> None:
    from types import SimpleNamespace

    schema = {
        "name": "catalog_check",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "max_results": {"type": "integer"},
                "enabled": {"type": "boolean"},
                "note": {"type": ["string", "null"]},
                "changes": {"type": "object"},
            },
            "required": ["pattern"],
        },
    }
    execute = Mock(return_value="ok")
    tools = SimpleNamespace(get_tools=lambda: [schema], execute_tool=execute)
    server = build_penguin_mcp_server(tools, allow_tools=["catalog_check"])
    host = server.create_fastmcp()
    async with memory.create_connected_server_and_client_session(host) as client:
        for extra in (
            {},
            {"enabled": False, "max_results": 0, "note": None},
            {"note": "text", "changes": {"recipe": None}},
        ):
            arguments = {"pattern": "Hello", **extra}
            reply = await client.call_tool("catalog_check", arguments)
            assert not reply.isError, reply
            execute.assert_called_with("catalog_check", arguments)
