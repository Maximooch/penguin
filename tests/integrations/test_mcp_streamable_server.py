"""Run the actual MCP HTTP ASGI app in memory, with socket creation fenced."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio

from penguin.config_security import load_env_defaults
from penguin.integrations.mcp import serve
from penguin.integrations.mcp.server import build_penguin_mcp_server
from penguin.integrations.mcp.streamable_server import (
    create_http_app,
    serve_http,
    validate_token,
)
from penguin.tools.tool_manager import ToolManager
from tests.multi.responses_wire import block_network

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytest.importorskip("mcp.server.transport_security")

_PORT = 9014
_URL = f"http://127.0.0.1:{_PORT}"
_TOKEN = "synthetic-token-for-local-mcp-tests-only"
_AUTH = f"Bearer {_TOKEN}"
_FLAGS = ["penguin", "--transport", "streamable-http", "--port", str(_PORT)]


@pytest_asyncio.fixture
async def manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ToolManager]:
    # On Windows asyncio creates a private socket pair during loop setup.
    # Install the guard on the running loop before constructing any client.
    block_network(monkeypatch)
    root = tmp_path / "selected"
    root.mkdir()
    (root / "inside.txt").write_text("inside-visible", encoding="utf-8")
    (root / ".env").write_text("secret-never-visible", encoding="utf-8")
    hidden = root / "subdirectory"
    hidden.mkdir()
    for name in (".env.staging", "db.key", "credentials.py", "custom.py"):
        (hidden / name).write_text("hidden = 'inside-never-visible'", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside-never-visible", encoding="utf-8")
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(root))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    for key in (
        "PENGUIN_YOLO",
        "PENGUIN_TOOL_ALLOWLIST_JSON",
        "PENGUIN_MCP_SERVERS_JSON",
    ):
        monkeypatch.delenv(key, raising=False)
    tools = ToolManager(
        {"security": {"denied_paths": ["subdirectory/custom.py"]}},
        lambda *_: None,
        fast_startup=True,
    )
    assert tools._file_root == str(root.resolve())
    discovery = Mock(side_effect=AssertionError("upstream discovery"))
    monkeypatch.setattr(tools.mcp_service, "get_tool_schemas", discovery)
    try:
        yield tools
    finally:
        tools.close_mcp()
        discovery.assert_not_called()


def _app(manager: ToolManager, **options: Any) -> Any:
    server = build_penguin_mcp_server(manager, transport="streamable-http", **options)
    return create_http_app(server, port=_PORT, token=_TOKEN)


async def _rpc(client: httpx.AsyncClient, method: str, **params: Any) -> dict[str, Any]:
    response = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={
            "authorization": _AUTH,
            "accept": "application/json, text/event-stream",
        },
    )
    assert response.status_code == 200, response.text
    assert "mcp-session-id" not in response.headers
    return response.json()


@pytest.mark.asyncio
async def test_handshake_and_call_are_stateless_local_and_read_only(
    manager: ToolManager,
) -> None:
    app = _app(manager)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_URL
        ) as client,
    ):
        ready = await _rpc(
            client,
            "initialize",
            protocolVersion="2025-06-18",
            capabilities={},
            clientInfo={"name": "offline", "version": "1"},
        )
        assert ready["result"]["capabilities"]["tools"]["listChanged"] is False
        listing = await _rpc(client, "tools/list")
        schemas = {tool["name"]: tool for tool in listing["result"]["tools"]}
        assert set(schemas) == {
            "read_file",
            "find_file",
            "list_files",
            "analyze_project",
            "grep_search",
        }
        assert "scope" not in schemas["grep_search"]["inputSchema"]["properties"]
        assert (await _rpc(client, "resources/list"))["result"]["resources"] == []
        assert (await _rpc(client, "prompts/list"))["result"]["prompts"] == []
        actual = await _rpc(
            client, "tools/call", name="read_file", arguments={"path": "inside.txt"}
        )
        assert "inside-visible" in actual["result"]["content"][0]["text"]
        for name, args in (
            ("find_file", {"filename": "*", "search_path": ".."}),
            ("list_files", {"path": ".."}),
        ):
            denied = await _rpc(client, "tools/call", name=name, arguments=args)
            assert "denied" in str(denied).lower()
            assert "outside.txt" not in str(denied)
        for path in (
            ".env",
            "../outside.txt",
            "subdirectory/.env.staging",
            "subdirectory/custom.py",
            "subdirectory/db.key",
        ):
            denied = await _rpc(
                client, "tools/call", name="read_file", arguments={"path": path}
            )
            assert "never-visible" not in str(denied)
            assert "denied" in str(denied).lower()
        for name, arguments in (
            ("list_files", {"path": "subdirectory", "show_hidden": True}),
            ("find_file", {"filename": "*", "include_hidden": True}),
            ("grep_search", {"pattern": "inside-", "k": 20}),
            ("analyze_project", {"directory": ".", "respect_gitignore": False}),
        ):
            report = await _rpc(client, "tools/call", name=name, arguments=arguments)
            assert "result" in report and not report["result"]["isError"], report
            assert "denied" not in str(report).lower()
            assert "error:" not in str(report).lower(), report
            for hidden in (
                "never-visible",
                ".env.staging",
                "db.key",
                "credentials.py",
                "custom.py",
            ):
                assert hidden not in str(report)
            if name == "find_file":
                assert "inside.txt" in str(report)
            elif name == "grep_search":
                assert "inside-visible" in str(report)
        for tool in (
            "write_file",
            "penguin_checkpoint_restore",
            "penguin_pm_update_task",
        ):
            denied = await _rpc(client, "tools/call", name=tool, arguments={})
            assert denied.get("error") or denied["result"]["isError"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "DELETE", "POST"])
async def test_authenticates_every_method_and_rejects_ambiguous_headers(
    manager: ToolManager, method: str, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app(manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_URL
    ) as client:
        for headers in (
            [],
            [("authorization", "Bearer wrong-token")],
            [("authorization", _AUTH), ("authorization", "Bearer other-operator")],
        ):
            denied = await client.request(method, "/mcp", headers=headers)
            assert denied.status_code == 401
            assert denied.headers["www-authenticate"] == "Bearer"
        for extra in (
            [("origin", "https://outside.test")],
            [("origin", _URL), ("origin", _URL)],
            [("host", "localhost")],
            [("host", "127.0.0.1:9011")],
            [("host", _URL[7:]), ("host", _URL[7:])],
        ):
            denied = await client.request(
                method, "/mcp", headers=[("authorization", _AUTH), *extra]
            )
            assert denied.status_code == 403
        denied = await client.request(
            method, "/mcp?token=no", headers={"authorization": _AUTH}
        )
        assert denied.status_code == 403
    assert _TOKEN not in caplog.text
    assert "wrong-token" not in caplog.text


@pytest.mark.asyncio
async def test_forwarded_loopback_claim_and_public_peer_are_not_trusted(
    manager: ToolManager,
) -> None:
    transport = httpx.ASGITransport(app=_app(manager), client=("192.0.2.1", 9001))
    async with httpx.AsyncClient(transport=transport, base_url=_URL) as client:
        denied = await client.post(
            "/mcp", headers={"authorization": _AUTH, "x-forwarded-for": "127.0.0.1"}
        )
        assert denied.status_code == 403


@pytest.mark.asyncio
async def test_stale_registrations_cannot_redirect_a_read(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(manager, allow_tools=["read_file"])
    execute = Mock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(manager, "execute_tool", execute)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_URL
        ) as client,
    ):
        listing = await _rpc(client, "tools/list")
        assert [tool["name"] for tool in listing["result"]["tools"]] == ["read_file"]
        monkeypatch.setitem(manager._tool_aliases, "read_file", "write_file")
        denied = await _rpc(
            client, "tools/call", name="read_file", arguments={"path": "inside.txt"}
        )
        assert "tool_not_exposed" in str(denied)
        assert not (await _rpc(client, "tools/list"))["result"]["tools"]
    execute.assert_not_called()


def test_no_disabled_protections_empty_catalog_or_unguarded_sdk_access(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = build_penguin_mcp_server(manager)
    with pytest.raises(ValueError, match="Select"):
        create_http_app(local, port=_PORT, token=_TOKEN)
    restricted = build_penguin_mcp_server(manager, transport="streamable-http")
    with pytest.raises(ValueError, match="create_http_app"):
        restricted.create_fastmcp()
    for allowed in ([], ["*"], ["execute_code"]):
        with pytest.raises(ValueError):
            _app(manager, allow_tools=allowed)
    monkeypatch.setattr(manager, "_permission_enabled", False)
    with pytest.raises(ValueError, match="permission checks"):
        _app(manager)


@pytest.mark.asyncio
async def test_serve_ignores_host_proxy_and_worker_environment(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uvicorn import Server

    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("UVICORN_HOST", "0.0.0.0")
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    serving = []

    async def inspect(server: Server) -> None:
        serving.append(server.config)

    monkeypatch.setattr(Server, "serve", inspect)
    server = build_penguin_mcp_server(manager, transport="streamable-http")
    await serve_http(server, port=_PORT, token=_TOKEN)
    (active,) = serving
    assert (active.host, active.port, active.workers) == ("127.0.0.1", _PORT, 1)
    assert not active.proxy_headers and not active.access_log


@pytest.mark.parametrize("token", [None, "", "a" * 31, "A" * 32 + "\n", "ü" * 32])
def test_invalid_bearer_is_never_echoed(token: str | None) -> None:
    with pytest.raises(ValueError) as failure:
        validate_token(token)
    assert not token or token not in str(failure.value)


@pytest.mark.parametrize(
    "flags",
    [
        ["--port", "22"],
        ["--port", "65536"],
        ["--allow-tool", "*"],
        ["--allow-tool", "execute_code"],
        ["--allow-checkpoint-restore", "one"],
        ["--allow-runtime-tools"],
        ["--host", "0.0.0.0"],
    ],
)
def test_cli_rejects_unsafe_server_options(
    flags: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", [*_FLAGS, *flags])
    with pytest.raises(SystemExit):
        serve.parse_args()


def test_process_token_is_captured_before_loading_project_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", _FLAGS)
    monkeypatch.setenv("PENGUIN_MCP_HTTP_TOKEN", _TOKEN)
    startup = AsyncMock()
    monkeypatch.setattr(serve, "_serve", startup)
    monkeypatch.setattr(
        "penguin.integrations.mcp.server.configure_stdio_logging", lambda: None
    )
    serve.main()
    assert startup.await_args.kwargs == {"http_token": _TOKEN}
    assert "PENGUIN_MCP_HTTP_TOKEN" not in os.environ


def test_dotenv_cannot_supply_http_authority_or_client_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    protected = (
        "PENGUIN_MCP_HTTP_TOKEN",
        "PENGUIN_MCP_SERVERS_JSON",
        "PENGUIN_TOOL_ALLOWLIST_JSON",
        "PENGUIN_TOOL_ENVIRONMENT",
    )
    for key in protected:
        monkeypatch.delenv(key, raising=False)
    source = tmp_path / ".env"
    source.write_text(
        "\n".join(f"{key}={_TOKEN}" for key in protected), encoding="utf-8"
    )
    load_env_defaults(str(source))
    assert not any(key in os.environ for key in protected)
