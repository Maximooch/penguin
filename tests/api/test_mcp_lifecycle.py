"""Authenticated MCP controls on a local ASGI app with a memory-only transport."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from penguin.integrations.mcp import manager as mcp
from penguin.tools.tool_manager import ToolManager
from penguin.web import routes
from penguin.web.mcp_routes import mcp_router
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

_PATH = "/api/v1/mcp"
_KEY = {"X-API-Key": "key-a"}
_OTHER = {"X-API-Key": "key-b"}


def test_web_app_mounts_host_controls_without_starting_the_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.web import app as web_app

    monkeypatch.setattr(web_app, "_ensure_env_loaded", lambda: None)
    monkeypatch.setenv("PENGUIN_API_KEYS", "local-app-test")
    monkeypatch.delenv("PENGUIN_A2A_API_KEY", raising=False)
    application = web_app.create_app()
    paths = application.openapi()["paths"]
    assert "get" in paths[_PATH]
    for action in ("refresh", "reconnect", "close"):
        assert "post" in paths[f"{_PATH}/{action}"]


@pytest.fixture
async def runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[SimpleNamespace]:
    for env in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(env, str(tmp_path))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "key-a,key-b")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "C" * 48)
    monkeypatch.setenv("PENGUIN_AUTH_STARTUP_TOKEN", "test-bootstrap")
    monkeypatch.setenv("LINK_API_KEY", "service-only")
    for env in ("PENGUIN_MCP_SERVERS_JSON", "PENGUIN_TOOL_ALLOWLIST_JSON"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(mcp, "HAS_MCP_SDK", True)
    transport = AsyncMock(
        return_value=SimpleNamespace(
            list_tools=AsyncMock(
                return_value=SimpleNamespace(tools=[SimpleNamespace(name="one")])
            )
        )
    )
    monkeypatch.setattr(mcp.MCPClientManager, "_open_session", transport)
    server = {
        "transport": "streamable_http",
        "url": "https://private.invalid/mcp",
        "http_headers": {"Authorization": "private-header"},
        "default_tools_approval_mode": "prompt",
    }
    tools = ToolManager(
        {"mcp": {"servers": {"example": server}}},
        lambda *_: None,
        fast_startup=True,
    )
    core = SimpleNamespace(tool_manager=tools)
    app = FastAPI()
    auth = app.state.auth_config = AuthConfig()
    app.add_middleware(AuthenticationMiddleware, config=auth)
    app.dependency_overrides[routes.get_core] = lambda: core
    app.include_router(mcp_router)
    app.include_router(routes.router)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="https://localhost",
        ) as client:
            yield SimpleNamespace(
                client=client, tools=tools, transport=transport, auth=auth
            )
    finally:
        await tools.mcp_service.shutdown()


@pytest.mark.asyncio
async def test_default_local_bootstrap_and_explicit_operator_commands(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PENGUIN_API_KEYS")
    runtime.auth.reload_from_env()
    client = runtime.client
    assert (await client.get(_PATH)).status_code == 401
    assert (await client.post(_PATH + "/refresh")).status_code == 401
    headers = {"X-API-Key": "test-bootstrap"}
    status = await client.get(_PATH, headers=headers)
    assert status.status_code == 200
    assert not status.json()["initialized"]
    assert "no-store" in status.headers["cache-control"]
    runtime.transport.assert_not_called()
    loop_thread = threading.get_ident()
    refresh = runtime.tools.mcp_service.refresh

    def checked_refresh() -> Any:
        assert threading.get_ident() != loop_thread
        return refresh()

    monkeypatch.setattr(runtime.tools.mcp_service, "refresh", checked_refresh)
    result = await client.get(_PATH + "?refresh=true", headers=headers)
    assert result.status_code == 200
    assert "private" not in result.text
    server = result.json()["servers"]["example"]
    assert server["default_tools_approval_mode"] == "prompt"
    assert server["tools"] == ["mcp__example__one"]
    assert server["catalogs"]["tools"]["count"] == 1
    assert "url" not in server and "command" not in server
    assert runtime.transport.await_count == 1
    missing = await client.post(
        _PATH + "/reconnect?server_name=missing", headers=headers
    )
    assert missing.status_code == 404
    assert runtime.transport.await_count == 1


@pytest.mark.asyncio
async def test_cookie_uses_its_verified_owner_and_rejects_cross_site_changes(
    runtime: SimpleNamespace,
) -> None:
    client = runtime.client
    (await client.post(_PATH + "/refresh", headers=_KEY)).raise_for_status()
    assert not (await client.get(_PATH, headers=_OTHER)).json()["initialized"]
    login = await client.post("/api/v1/auth/session", json={"token": "key-a"})
    login.raise_for_status()
    assert (await client.get(_PATH)).json()["initialized"]
    cross = {"Origin": "https://other.invalid"}
    assert (await client.post(_PATH + "/close", headers=cross)).status_code == 403
    assert (await client.get(_PATH + "?refresh=true", headers=cross)).status_code == 403
    same = {"Origin": "https://localhost"}
    closed = await client.post(_PATH + "/close", headers=same)
    assert closed.json()["closed"]
    assert (await client.get(_PATH, headers=_KEY)).json()["closed"]
    assert not (await client.get(_PATH, headers=_OTHER)).json()["closed"]
    assert runtime.transport.await_count == 1
    reopened = await client.post(_PATH + "/reconnect", headers=same)
    assert not reopened.json()["closed"]
    assert runtime.transport.await_count == 2


@pytest.mark.asyncio
async def test_disabled_auth_allows_only_passive_aggregate_status(
    runtime: SimpleNamespace,
) -> None:
    runtime.auth.auth_enabled = False
    runtime.tools.refresh_mcp_tools()
    client = runtime.client
    result = (await client.get(_PATH)).json()
    assert result["server_count"] == 1 and result["servers"] == {}
    assert result["tool_count"] == 1
    assert (await client.get(_PATH + "?refresh=true")).status_code == 403
    for name in ("refresh", "close", "reconnect"):
        assert (await client.post(f"{_PATH}/{name}")).status_code == 403
    assert runtime.transport.await_count == 1
    assert not runtime.tools.get_mcp_status()["closed"]


@pytest.mark.asyncio
async def test_service_and_startup_policy_cannot_launch_external_programs(
    runtime: SimpleNamespace,
) -> None:
    client = runtime.client
    denied = await client.post(
        _PATH + "/refresh", headers={"X-API-Key": "service-only"}
    )
    assert denied.status_code == 403
    tools = runtime.tools
    tools.tool_capability_policy = tools.tool_capability_policy.restrict(
        frozenset({"read_file"})
    )
    denied = await client.post(_PATH + "/refresh", headers=_KEY)
    assert denied.status_code == 403
    assert not (await client.get(_PATH, headers=_KEY)).json()["enabled"]
    runtime.transport.assert_not_called()
