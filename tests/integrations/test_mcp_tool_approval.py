"""Server approval floors using real dispatch with an in-memory MCP session."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.integrations.mcp import manager as mcp
from penguin.integrations.mcp.config import MCPServerConfig, load_mcp_server_configs
from penguin.security.approval import ApprovalScope, get_approval_manager
from penguin.security.tool_approval import ToolGrant
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.providers.mcp import MCPToolProvider, mcp_provider_scope
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_PUBLIC = "mcp__example__do_work"
_CTX = {"session_id": "active"}


class _Session:
    def __init__(self, annotations: dict[str, Any], raw: str):
        self.annotations = annotations
        self.raw = raw
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.on_tools_list_changed: Callable[[], None] = lambda: None

    async def list_tools(self) -> Any:
        return SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name=self.raw, annotations=SimpleNamespace(**self.annotations)
                )
            ]
        )

    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, str]:
        self.calls.append((name, args))
        return {"result": "complete"}


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Any]]:
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    monkeypatch.setattr(mcp, "HAS_MCP_SDK", True)
    approvals = get_approval_manager()
    approvals.reset()
    providers = []

    def start(
        mode: str,
        annotations: dict[str, Any] | None = None,
        *,
        raw: str = "do-work",
        remote: bool = False,
    ) -> tuple[ToolManager, _Session]:
        config = (
            {
                "transport": "streamable_http",
                "url": "https://private-server.invalid/mcp",
            }
            if remote
            else {"command": "never-launched"}
        )
        config["default_tools_approval_mode"] = mode
        manager = ToolManager(
            {"mcp": {"servers": {"example": config}}},
            lambda *_: None,
            fast_startup=True,
        )
        provider = manager._mcp_provider
        providers.append(provider)
        session = _Session(annotations or {}, raw)

        async def fake(*_args: Any) -> _Session:
            return session

        provider.manager._open_session = fake
        manager.get_tools()
        return manager, session

    try:
        yield start
    finally:
        for provider in providers:
            provider.close()
        approvals.reset()


@pytest.mark.parametrize("mode", ["", None, 0, "always", "ask", "allow", True])
def test_unknown_modes_never_default_to_auto(mode: Any) -> None:
    with pytest.raises(ValueError, match="default_tools_approval_mode"):
        MCPServerConfig.from_mapping(
            "s", {"command": "x", "default_tools_approval_mode": mode}
        )


def test_aliases_and_empty_allowlist_are_explicit() -> None:
    server = MCPServerConfig.from_mapping(
        "s",
        {
            "command": "unused",
            "defaultToolsApprovalMode": "writes",
            "enabled_tools": [],
        },
    )
    assert server.default_tools_approval_mode == "writes"
    assert not server.allows_tool("any")
    with pytest.raises(ValueError, match="Duplicate"):
        load_mcp_server_configs(
            {
                "mcp": {
                    "servers": {
                        "one": {"command": "unused"},
                        "other": {"name": "one", "command": "unused"},
                    }
                }
            }
        )


def test_provider_honors_typed_config_without_discovering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.config_schema import Config

    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    config = Config(mcp={"servers": {"typed": {"command": "never-launched"}}})
    provider = MCPToolProvider(config)
    assert provider.enabled
    assert not provider.status()["initialized"]


@pytest.mark.parametrize("remote", [False, True])
def test_mcp_arguments_cannot_satisfy_network_allowlists(
    connect: Callable[..., Any], remote: bool
) -> None:
    manager, session = connect("approve", remote=remote)
    ctx = _CTX | {
        "approval_policy": {
            "network": "allow",
            "allowLists": {"networkHosts": ["approved.invalid"]},
        }
    }
    result = json.loads(
        manager.execute_tool(_PUBLIC, {"target": "https://approved.invalid"}, ctx)
    )
    assert result["status"] == "pending_approval"
    assert "approved.invalid" not in str(result)
    assert not session.calls


@pytest.mark.parametrize(
    ("mode", "annotations", "prompt", "risk"),
    [
        ("auto", {}, False, "unknown"),
        ("approve", {"destructiveHint": True}, False, "destructive"),
        ("prompt", {"readOnlyHint": True}, True, "read_only_hint"),
        ("writes", {"readOnlyHint": True}, False, "read_only_hint"),
        ("writes", {"readOnlyHint": "true"}, True, "unknown"),
        ("writes", {"readOnlyHint": False}, True, "may_write"),
        (
            "writes",
            {"readOnlyHint": True, "destructiveHint": True},
            True,
            "destructive",
        ),
        ("writes", {}, True, "unknown"),
    ],
)
def test_mode_matrix(
    connect: Callable[..., Any],
    mode: str,
    annotations: dict[str, Any],
    prompt: bool,
    risk: str,
) -> None:
    manager, session = connect(mode, annotations)
    schema = next(t for t in manager.get_tools() if t["name"] == _PUBLIC)
    assert schema["metadata"]["mcp_approval"]["risk"] == risk
    result = json.loads(manager.execute_tool(_PUBLIC, {"action": "run"}, _CTX))
    if prompt:
        assert result["status"] == "pending_approval"
        assert result["mcp"]["approval_mode"] == mode
        assert result["mcp"]["risk"] == risk
        assert not session.calls
    else:
        assert result["status"] == "ok"
        assert session.calls == [("do-work", {"action": "run"})]


def test_browser_hint_cannot_suppress_prompt(connect: Callable[..., Any]) -> None:
    manager, session = connect("writes", {"readOnlyHint": True}, raw="browser_click")
    result = json.loads(manager.execute_tool("mcp__example__browser_click", {}, _CTX))
    assert result["status"] == "pending_approval"
    assert result["mcp"]["risk"] == "browser"
    assert not session.calls


@pytest.mark.parametrize("mode", ["auto", "approve", "prompt", "writes"])
def test_no_mode_can_relax_request_or_read_only_restriction(
    connect: Callable[..., Any],
    mode: str,
) -> None:
    manager, session = connect(mode, {"readOnlyHint": True})
    for extra in (
        {"permission_mode": "read_only"},
        {"approval_policy": {"network": "deny"}},
    ):
        result = json.loads(manager.execute_tool(_PUBLIC, {}, _CTX | extra))
        assert result["error"] == "permission_denied"
    result = json.loads(
        manager.execute_tool(
            _PUBLIC, {}, _CTX | {"approval_policy": {"network": "ask"}}
        )
    )
    assert result["status"] == "pending_approval"
    assert "example" in result["reason"] and "read_only_hint" in result["reason"]
    assert not session.calls


@pytest.mark.parametrize("yolo", [False, True])
def test_explicit_server_policy_restricts_direct_lookup_and_yolo(
    monkeypatch: pytest.MonkeyPatch,
    connect: Callable[..., Any],
    yolo: bool,
) -> None:
    if yolo:
        monkeypatch.setenv("PENGUIN_YOLO", "1")
    tools, denied = connect("deny")
    assert not tools.has_tool(_PUBLIC)
    assert (
        json.loads(tools.execute_tool(_PUBLIC, {}, _CTX))["error"]
        == "permission_denied"
    )
    assert not denied.calls
    tools, pending = connect("prompt")
    response = json.loads(tools.get_tool(_PUBLIC)(action="test"))
    assert response["status"] == "pending_approval"
    assert not pending.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_approvals_cover_exact_discovery_and_hide_credentials(
    connect: Callable[..., Any], changed: bool
) -> None:
    manager, session = connect("prompt", remote=True)
    approvals = get_approval_manager()
    queue: asyncio.Queue[Any] = asyncio.Queue()
    approvals.on_request_created(queue.put_nowait)
    args = {
        "action": "publish",
        "token": "private-value",
        "url": "https://private.example",
    }
    task = asyncio.create_task(manager.execute_tool_async(_PUBLIC, args, _CTX))
    try:
        request = await asyncio.wait_for(queue.get(), timeout=2)
        assert not session.calls and request.operation == "network.post"
        assert "private" not in str((request.context, request.reason, request.resource))
        assert request.context["mcp"] == {
            "server": "example",
            "tool": "do-work",
            "transport": "streamable_http",
            "approval_mode": "prompt",
            "risk": "unknown",
            "requires_prompt": True,
        }
        assert request.context["tool_input"]["action"] == "publish"
        assert not request.context["can_enable_full_access"]
        if changed:
            session.annotations = {"destructiveHint": True}
            session.on_tools_list_changed()
        approvals.approve(request.id, scope=ApprovalScope.SESSION)
        result = json.loads(await asyncio.wait_for(task, timeout=2))
        if changed:
            assert result["error"] == "mcp_tool_error"
            assert not session.calls
        else:
            assert result["status"] == "ok"
            assert session.calls == [("do-work", args)]
        second = json.loads(manager.execute_tool(_PUBLIC, args, _CTX))
        assert second["status"] == "pending_approval"
        assert second["approval_id"] != request.id
        assert second["mcp"]["risk"] == ("destructive" if changed else "unknown")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        approvals.remove_callback(queue.put_nowait)


def test_grant_cannot_move_between_mcp_providers(connect: Callable[..., Any]) -> None:
    manager, first = connect("auto")
    other, second = connect("auto")
    call = prepare_tool_call(manager, _PUBLIC, {}, _CTX)
    assert not isinstance(call, str)
    with mcp_provider_scope(manager, other._mcp_provider):
        result = json.loads(manager._dispatch_granted(ToolGrant(manager, call)))
    assert result["error"] == "permission_denied"
    assert first.calls == second.calls == []


def test_unpublished_mcp_call_cannot_open_a_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    provider = MCPToolProvider({"mcp": {"servers": {"example": {"command": "unused"}}}})
    monkeypatch.setattr(
        provider, "_create_manager", lambda: pytest.fail("unapproved discovery")
    )
    with mcp_provider_scope(manager, provider):
        result = json.loads(manager.execute_tool(_PUBLIC, {}, _CTX))
    assert result["error"] == "permission_denied"
