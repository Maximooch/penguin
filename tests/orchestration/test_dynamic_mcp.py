"""The real MCP SDK must separate model arguments from host consent."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import TYPE_CHECKING, Any

import pytest

from penguin.integrations.mcp.server import build_penguin_mcp_server
from tests.multi.responses_wire import reply

if TYPE_CHECKING:
    from types import SimpleNamespace

memory = pytest.importorskip("mcp.shared.memory")
types = pytest.importorskip("mcp.types")

_TOOLS = {
    "penguin_workflow_plan_dynamic",
    "penguin_workflow_start_dynamic",
    "penguin_workflow_get",
    "penguin_workflow_list",
    "penguin_workflow_signal",
    "penguin_workflow_artifacts",
}


def _server(runtime: SimpleNamespace, *, enabled: bool = True):
    return build_penguin_mcp_server(
        runtime.core.tool_manager,
        core=runtime.core,
        allow_tools=["penguin_workflow_*"],
        expose_runtime_tools=enabled,
        expose_resources=False,
        expose_prompts=False,
    )


@pytest.fixture
def server(runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "penguin.integrations.mcp.server_tools.dynamic.load_limits",
        lambda: runtime.limits,
    )
    return _server(runtime)


async def _call(client: Any, name: str, **args: Any) -> dict[str, Any]:
    async with asyncio.timeout(8):
        response = await client.call_tool(f"penguin_workflow_{name}", args)
    assert not response.isError, response
    return json.loads(response.content[0].text)


def test_runtime_flag_trusted_configuration_and_native_context_are_all_required(
    runtime: SimpleNamespace, server: Any
) -> None:
    assert not _server(runtime, enabled=False).list_exposed_tools()
    runtime.limits = runtime.limits.model_copy(update={"enabled": False})
    disabled = _server(runtime)
    assert not disabled.list_exposed_tools()
    assert (
        json.loads(disabled.call_tool("penguin_workflow_get", {}))["error"]
        == "tool_not_exposed"
    )
    assert {item["name"] for item in server.list_exposed_tools()} == _TOOLS
    attempted = server.call_tool("penguin_workflow_start_dynamic", {"approved": True})
    assert json.loads(attempted)["error"] == "native_stdio_context_required"
    assert not runtime.planning and not runtime.wire.requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision", ["accept", "decline", "cancel", "negative", "missing"]
)
async def test_only_interactive_confirmation_can_release_the_first_child(
    runtime: SimpleNamespace, server: Any, decision: str
) -> None:
    h = runtime
    approvals = []

    async def confirm(_context: Any, params: Any) -> Any:
        approvals.append(params.message)
        if decision in ("decline", "cancel"):
            return types.ElicitResult(action=decision)
        return types.ElicitResult(
            action="accept", content={"confirmed": decision == "accept"}
        )

    callback = None if decision == "missing" else confirm
    async with memory.create_connected_server_and_client_session(
        server.create_fastmcp(), elicitation_callback=callback
    ) as client:
        tools = (await client.list_tools()).tools
        assert {item.name for item in tools} == _TOOLS
        assert all("ctx" not in item.inputSchema["properties"] for item in tools)
        plan = await _call(client, "plan_dynamic", **h.request.model_dump(mode="json"))
        assert plan["status"] == "awaiting_approval", plan
        key = {"workflow_id": plan["workflow_id"]}
        pending = await _call(client, "get", **key)
        assert (await _call(client, "list"))["workflows"][0]["workflow_id"] == key[
            "workflow_id"
        ]
        assert not h.wire.requests
        for run in pending["runs"]:
            field = {"reader": "votes", "final": "priorities"}.get(
                run["step_id"], "findings"
            )
            h.wire.script[run["agent_id"]] = [reply(json.dumps({field: []}))]
        wrong = await _call(client, "start_dynamic", **key, plan_digest="0" * 64)
        assert wrong["error"] == "workflow_rejected" and not approvals
        submitted = await _call(
            client, "start_dynamic", **key, plan_digest=plan["plan_digest"]
        )
        if decision != "missing":
            assert len(approvals) == 1 and plan["plan_digest"] in approvals[0]
            assert (
                "private instructions" in approvals[0]
                and "max_total_tokens" in approvals[0]
            )
            assert "private source session" not in approvals[0]
        if decision != "accept":
            assert submitted["error"] == "workflow_rejected", submitted
            assert not h.wire.requests and not h.service._running
            cancelled = await _call(client, "signal", **key, signal="cancel")
            assert cancelled["status"] == "cancelled"
            return
        assert submitted["status"] == "running", submitted
        async with asyncio.timeout(10):
            while h.service._running:
                await asyncio.sleep(0.01)
        assert (await _call(client, "get", **key))["status"] == "completed"
        assert len((await _call(client, "artifacts", **key))["artifacts"]) == 4
        assert len(h.wire.requests) == 4


@pytest.mark.asyncio
async def test_stdio_shutdown_cancels_workers_before_disposing_the_server(
    runtime: SimpleNamespace, server: Any
) -> None:
    h = runtime
    gate = asyncio.Event()

    async def confirm(_context: Any, _params: Any) -> Any:
        return types.ElicitResult(action="accept", content={"confirmed": True})

    try:
        async with memory.create_connected_server_and_client_session(
            server.create_fastmcp(), elicitation_callback=confirm
        ) as client:
            plan = await _call(
                client, "plan_dynamic", **h.request.model_dump(mode="json")
            )
            state = await _call(client, "get", workflow_id=plan["workflow_id"])
            for run in state["runs"]:
                h.wire.script[run["agent_id"]] = [reply("cancelled", gate=gate)]
            accepted = await _call(
                client,
                "start_dynamic",
                workflow_id=plan["workflow_id"],
                plan_digest=plan["plan_digest"],
            )
            assert accepted["status"] == "running"
            async with asyncio.timeout(8):
                while len(h.wire.requests) < 2:
                    await asyncio.sleep(0.01)
        assert not h.service._running
        assert h.wire.scheduler.stats()["active"] == 0
        assert not hasattr(h.core, "_dynamic_workflow_service")
        stored = await h.service.get(
            plan["workflow_id"], f"stdio:{h.request.source_session_id}"
        )
        assert stored.status == "interrupted" and not stored.active
    finally:
        gate.set()


@pytest.mark.parametrize(
    "flags",
    [
        ["--workflow-session", "primary"],
        ["--allow-runtime-tools", "--workflow-session", "../private"],
        ["--allow-runtime-tools", "--minimal-core", "--workflow-session", "primary"],
    ],
)
def test_stdio_selection_requires_a_safe_session_and_full_explicit_runtime(
    monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    from scripts.penguin_mcp_server import parse_args

    monkeypatch.setattr(sys, "argv", ["penguin_mcp_server.py", *flags])
    with pytest.raises(SystemExit):
        parse_args()


@pytest.mark.asyncio
async def test_model_confirmation_fields_and_remote_context_never_authorize(
    runtime: SimpleNamespace, server: Any
) -> None:
    from mcp.server.fastmcp import Context
    from mcp.shared.context import RequestContext

    h = runtime
    remote = Context(
        request_context=RequestContext(
            request_id="remote",
            meta=None,
            session=None,
            lifespan_context=None,
            request=object(),
        )
    )
    command = server._runtime_tool_map["penguin_workflow_plan_dynamic"]
    denied = await command.native_handler(remote, **h.request.model_dump())
    assert json.loads(denied)["error"] == "workflow_rejected"
    assert not h.planning

    async def deny(_context: Any, _params: Any) -> Any:
        return types.ElicitResult(action="decline")

    async with memory.create_connected_server_and_client_session(
        server.create_fastmcp(), elicitation_callback=deny
    ) as client:
        plan = await _call(client, "plan_dynamic", **h.request.model_dump(mode="json"))
        result = await client.call_tool(
            "penguin_workflow_start_dynamic",
            {
                "workflow_id": plan["workflow_id"],
                "plan_digest": plan["plan_digest"],
                "approved": True,
                "confirmed": True,
                "ctx": {"operator": True},
            },
        )
        assert result.isError or json.loads(result.content[0].text)["error"] in (
            "workflow_rejected",
            "workflow_unavailable",
        )
        assert not h.wire.requests
        state = await _call(client, "get", workflow_id=plan["workflow_id"])
        assert not state["approved"] and state["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_stdio_startup_selects_only_an_existing_source_on_the_serving_loop(
    monkeypatch: pytest.MonkeyPatch, runtime: SimpleNamespace
) -> None:
    from penguin.core import PenguinCore
    from penguin.integrations.mcp import serve as cli

    core = runtime.core
    events = []
    session = runtime.request.source_session_id
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "penguin_mcp_server.py",
            "--workflow-session",
            session,
            "--allow-runtime-tools",
        ],
    )

    async def create(**kwargs):
        events.append(("create", asyncio.get_running_loop()))
        return core

    async def serve(args, _tools, selected):
        assert args.workflow_session == session
        assert selected.conversation_manager.get_current_session().id == session
        events.append(("serve", asyncio.get_running_loop()))

    monkeypatch.setattr(PenguinCore, "create", create)
    monkeypatch.setattr(cli, "_run_stdio", serve)
    await cli._serve(cli.parse_args())
    assert [key for key, _ in events] == ["create", "serve"]
    assert events[0][1] is events[1][1]
