"""Offline MCP client login, refresh, grant isolation and revocation tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from penguin.cli import entrypoint
from penguin.config_mcp import filter_project_mcp
from penguin.integrations.mcp import login
from penguin.integrations.mcp.config import MCPServerConfig
from penguin.integrations.mcp.manager import MCPClientManager
from penguin.integrations.mcp.oauth_config import OAuthConfig, OAuthRequired
from penguin.integrations.mcp.operator import mcp_operator_scope, operator_access
from penguin.security.approval_owner import approval_owner_scope
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.providers.mcp import MCPToolProvider
from penguin.tools.providers.mcp_service import MCPService, mcp_web_scope
from tests.multi.responses_wire import block_network

if TYPE_CHECKING:
    from pathlib import Path

pytest.importorskip("mcp.client.auth.oauth2")
from penguin.integrations.mcp import oauth_client, oauth_storage
from penguin.integrations.mcp.oauth_flow import authorize
from penguin.integrations.mcp.oauth_storage import GrantStore, SDKStorage

RESOURCE = "https://mcp.test/mcp"
ISSUER = "https://identity.test"
METADATA = "https://mcp.test/.well-known/oauth-protected-resource/mcp"
SETTINGS = {
    "transport": "streamable_http",
    "url": RESOURCE,
    "oauth": {"issuer": ISSUER, "scopes": ["files.read"]},
}
SERVER = MCPServerConfig.from_mapping("files", SETTINGS)


class Vault:
    """In-memory substitute that never accesses a keyring or user profile."""

    row: dict[str, Any] | None = None
    available = True

    def check_available(self) -> None:
        if not self.available:
            raise RuntimeError("private-backend-detail")

    def read(self) -> dict[str, Any] | None:
        return deepcopy(self.row)

    def write(self, data: dict[str, Any]) -> None:
        self.row = deepcopy(data)

    def delete(self) -> None:
        self.row = None

    def transaction(self) -> nullcontext[None]:
        return nullcontext()


class Wire:
    """Act as the browser, resource server and issuer on an in-memory transport."""

    uri = "http://127.0.0.1:8617/callback"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.authorization: dict[str, list[str]] = {}
        self.transport = httpx.MockTransport(self.handle)
        self.challenge = f'Bearer resource_metadata="{METADATA}", scope="files.read"'
        self.resource = {
            "resource": RESOURCE,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["files.read"],
        }
        self.issuer = {
            "issuer": ISSUER,
            "registration_endpoint": f"{ISSUER}/register",
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "code_challenge_methods_supported": ["S256"],
        }
        self.token = {
            "access_token": "synthetic-access",
            "token_type": "Bearer",
            "scope": "files.read",
            "refresh_token": "synthetic-refresh",
            "expires_in": 600,
        }
        self.status = 200
        self.bad_state = False
        self.grant_type = ""
        self.ready = asyncio.Event()
        self.proceed = asyncio.Event()
        self.proceed.set()

    async def open(self, url: str) -> None:
        assert url.startswith(f"{ISSUER}/authorize?")
        self.authorization = parse_qs(urlsplit(url).query)
        assert self.authorization["redirect_uri"] == [self.uri]
        assert self.authorization["code_challenge_method"] == ["S256"]
        assert self.authorization["resource"] == [RESOURCE]
        assert self.authorization["scope"] == ["files.read"]
        self.ready.set()

    async def receive(self) -> tuple[str, str]:
        await self.proceed.wait()
        state = (
            "synthetic-bad-state" if self.bad_state else self.authorization["state"][0]
        )
        return "synthetic-code", state

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        if url == RESOURCE:
            if "Authorization" in request.headers:
                assert (
                    request.headers["Authorization"]
                    == f"Bearer {self.token['access_token']}"
                )
                return httpx.Response(self.status, json={"ok": True})
            assert json.loads(request.content)["method"] == "initialize"
            return httpx.Response(401, headers={"WWW-Authenticate": self.challenge})
        assert not request.headers.get("authorization")
        if url == METADATA:
            return httpx.Response(200, json=self.resource)
        if url == f"{ISSUER}/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=self.issuer)
        if url == f"{ISSUER}/register":
            registration = json.loads(request.content)
            assert registration["redirect_uris"] == [self.uri]
            assert registration["scope"] == "files.read"
            assert registration["token_endpoint_auth_method"] == "none"
            return httpx.Response(
                201, json={**registration, "client_id": "synthetic-client"}
            )
        if url == f"{ISSUER}/token":
            data = parse_qs(request.content.decode())
            assert data["client_id"] == ["synthetic-client"]
            assert data["resource"] == [RESOURCE]
            self.grant_type = data["grant_type"][0]
            if self.grant_type == "authorization_code":
                assert data["code"] == ["synthetic-code"]
                digest = hashlib.sha256(data["code_verifier"][0].encode()).digest()
                assert self.authorization["code_challenge"] == [
                    base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                ]
            else:
                assert self.grant_type == "refresh_token"
                assert data["refresh_token"] == ["synthetic-refresh"]
            return httpx.Response(200, json=self.token)
        pytest.fail(f"Unexpected OAuth request to {url}")


@pytest.fixture
async def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    block_network(monkeypatch)
    stores: dict[str, Vault] = {}
    monkeypatch.setattr(
        oauth_storage, "_desktop_store", lambda key: stores.setdefault(key, Vault())
    )
    return Wire()


@pytest.mark.parametrize(
    "invalid",
    [
        {"transport": "sse"},
        {"command": "proxy"},
        {"url": "http://mcp.test"},
        {"url": "https://user:password@mcp.test"},
        {"url": f"{RESOURCE}?token=bad"},
        {"envHttpHeaders": {"X-Session": "UNTRUSTED"}},
        {"http_headers": {"X-Session": "literal"}},
        {"bearerTokenEnvVar": "OTHER"},
        {"oauth": True},
        {"oauth": {"issuer": ISSUER}},
        {"oauth": {"issuer": "file://bad", "scopes": ["read"]}},
        {"oauth": {"issuer": ISSUER, "scopes": ["read", "read"]}},
        {"oauth": {"issuer": ISSUER, "scopes": ["read write"]}},
        {"oauth": {"issuer": ISSUER, "scopes": ["read"], "secret": "no"}},
    ],
)
def test_bad_declarations_rejected(invalid: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        MCPServerConfig.from_mapping("files", {**SETTINGS, **invalid})


def test_project_cannot_select_desktop_oauth() -> None:
    project = {"mcp": {"servers": {"files": SETTINGS}}}
    user = {"mcp": {"trust_project_mcp": True, "trust_project_remote_mcp": True}}
    filter_project_mcp(project, user, None)
    assert not project


@pytest.mark.asyncio
async def test_interactive_pkce_grant_and_policy_binding(wire: Wire) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    assert wire.calls == [
        RESOURCE,
        METADATA,
        f"{ISSUER}/.well-known/oauth-authorization-server",
        f"{ISSUER}/register",
        f"{ISSUER}/token",
    ]
    record = GrantStore(SERVER).read()
    loaded, metadata = await SDKStorage.restore(SERVER, record)
    assert loaded.tokens.access_token == "synthetic-access"
    assert loaded.tokens.refresh_token == "synthetic-refresh"
    assert str(metadata.token_endpoint) == f"{ISSUER}/token"
    assert "synthetic" not in repr(loaded)
    for other in (
        replace(SERVER, url=f"{RESOURCE}/other"),
        replace(SERVER, name="renamed"),
        replace(SERVER, oauth=OAuthConfig(ISSUER, ("other",))),
        replace(SERVER, oauth=OAuthConfig(f"{ISSUER}/tenant", ("files.read",))),
    ):
        assert GrantStore(other).read() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("point", "field", "value", "count"),
    [
        ("resource", "resource", "https://mcp.test", 2),
        ("resource", "authorization_servers", ["https://other.test"], 2),
        ("issuer", "issuer", ISSUER + "/another-tenant", 3),
        ("issuer", "token_endpoint", "https://other.test/token", 3),
        ("issuer", "registration_endpoint", "http://identity.test/register", 3),
        ("issuer", "authorization_endpoint", ISSUER + "/token", 3),
        ("issuer", "code_challenge_methods_supported", ["plain"], 3),
        ("token", "scope", "files.read files.write", 5),
        ("token", "expires_in", 0, 5),
        ("token", "access_token", "synthetic\r\nOther: invalid", 5),
    ],
)
async def test_untrusted_exchange_stops_before_follow_up_request(
    wire: Wire, point: str, field: str, value: Any, count: int
) -> None:
    getattr(wire, point)[field] = value
    with pytest.raises(OAuthRequired):
        await authorize(SERVER, wire, transport=wire.transport)
    assert len(wire.calls) == count
    assert not GrantStore(SERVER).read()


@pytest.mark.asyncio
async def test_neither_server_selected_discovery_nor_extra_scope_is_accepted(
    wire: Wire,
) -> None:
    wire.challenge = 'Bearer resource_metadata="https://other.test/prm"'
    with pytest.raises(OAuthRequired):
        await authorize(SERVER, wire, transport=wire.transport)
    assert wire.calls == [RESOURCE]
    wire.calls.clear()
    wire.challenge = 'Bearer scope="files.read files.write"'
    with pytest.raises(OAuthRequired):
        await authorize(SERVER, wire, transport=wire.transport)
    assert len(wire.calls) == 3
    assert not wire.authorization


@pytest.mark.asyncio
async def test_no_keyring_means_no_discovery_or_browser(wire: Wire) -> None:
    GrantStore(SERVER)._store.available = False
    with pytest.raises(OAuthRequired) as caught:
        await authorize(SERVER, wire, transport=wire.transport)
    assert not wire.calls
    assert "private-backend-detail" not in str(caught.value)


@pytest.mark.asyncio
async def test_bad_state_never_writes_or_logs_the_callback(
    wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    wire.bad_state = True
    with pytest.raises(OAuthRequired) as caught:
        await authorize(SERVER, wire, transport=wire.transport)
    assert not wire.grant_type and not GrantStore(SERVER).read()
    for value in (
        "synthetic-bad-state",
        "synthetic-code",
        wire.authorization["state"][0],
    ):
        assert value not in caplog.text + str(caught.value)


@pytest.mark.asyncio
async def test_cancelled_login_leaves_previous_grant_usable(wire: Wire) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    previous = GrantStore(SERVER).read()
    wire.proceed.clear()
    wire.ready.clear()
    login = asyncio.create_task(authorize(SERVER, wire, transport=wire.transport))
    await asyncio.wait_for(wire.ready.wait(), 2)
    login.cancel()
    with pytest.raises(asyncio.CancelledError):
        await login
    assert GrantStore(SERVER).read() == previous


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [True, False])
async def test_logout_wins_over_a_delayed_login(wire: Wire, existing: bool) -> None:
    if existing:
        await authorize(SERVER, wire, transport=wire.transport)
    wire.proceed.clear()
    wire.ready.clear()
    login = asyncio.create_task(authorize(SERVER, wire, transport=wire.transport))
    await asyncio.wait_for(wire.ready.wait(), 2)
    GrantStore(SERVER).delete()
    wire.proceed.set()
    with pytest.raises(OAuthRequired):
        await login
    assert GrantStore(SERVER).read() is None


def _operator_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("PENGUIN_CONFIG_PATH", raising=False)
    path = tmp_path / "penguin" / "config.yml"
    path.parent.mkdir()
    return path


def test_login_uses_only_selected_operator_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _operator_profile(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".penguin").mkdir()
    project = {"mcp": {"servers": {"files": SETTINGS}}}
    (tmp_path / ".penguin" / "config.yml").write_text(json.dumps(project))
    with pytest.raises(OAuthRequired):
        login._server("files", logout=False)
    path.write_text(json.dumps(project))
    assert login._server("files", logout=False) == SERVER
    project["mcp"]["enabled"] = False
    path.write_text(json.dumps(project))
    with pytest.raises(OAuthRequired):
        login._server("files", logout=False)
    assert login._server("files", logout=True) == SERVER
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", ".penguin/config.yml")
    with pytest.raises(OAuthRequired):
        login._server("files", logout=False)


@pytest.mark.asyncio
async def test_loopback_callback_validates_host_target_and_state_once(
    wire: Wire,
) -> None:
    callback = login._Callback(ISSUER)
    callback.state = "expected"
    callback.host = "127.0.0.1:8617"
    raw = (
        f"GET {callback.path}?state=expected&code=fake HTTP/1.1\r\n"
        f"Host: {callback.host}\r\n\r\n"
    )
    for invalid in (
        raw.replace(callback.path, "/wrong"),
        raw.replace(callback.host, "localhost:8617"),
        raw.replace("Host:", "Host: attacker\r\nHost:"),
        raw.replace("expected", "wrong"),
        raw.replace("expected", "expected&state=expected"),
        raw.replace("expected", "expected&iss=other"),
        raw.replace("GET", "POST"),
    ):
        assert not callback._accept(invalid.encode())
        assert not callback._result.done()
    assert callback._accept(raw.encode())
    assert await callback.receive() == ("fake", "expected")
    assert not callback._accept(raw.encode())


@pytest.mark.asyncio
async def test_desktop_store_encrypts_even_large_tokens_and_forgets_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from penguin.security import desktop_store

    pytest.importorskip("cryptography.fernet")

    block_network(monkeypatch)
    path = _operator_profile(tmp_path, monkeypatch)
    keys: dict[tuple[str, str], str] = {}

    class Keyring:
        def get_password(self, service: str, username: str) -> str | None:
            return keys.get((service, username))

        def set_password(self, service: str, username: str, value: str) -> None:
            keys[(service, username)] = value

        def delete_password(self, service: str, username: str) -> None:
            del keys[(service, username)]

    monkeypatch.setattr(desktop_store, "_native_keyring", Keyring)
    wire = Wire()
    wire.token["access_token"] *= 400
    await authorize(SERVER, wire, transport=wire.transport)
    row = GrantStore(SERVER).read()
    assert row["tokens"]["access_token"] == wire.token["access_token"]
    files = list(path.parent.glob("mcp-oauth/*.vault"))
    assert len(files) == 1 and len(keys) == 1
    assert b"synthetic" not in files[0].read_bytes()
    assert "synthetic" not in repr(keys)
    await login._run(SERVER, logout=True)
    assert not files[0].exists() and not keys


@pytest.mark.asyncio
async def test_runtime_uses_stored_access_then_rejects_logout_and_relogin(
    wire: Wire,
) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    async with await oauth_client.resource_client(
        SERVER, transport=wire.transport
    ) as client:
        wire.calls.clear()
        response = await client.post(RESOURCE)
        assert response.json() == {"ok": True}
        assert wire.calls == [RESOURCE]
        GrantStore(SERVER).delete()
        with pytest.raises(OAuthRequired):
            await client.get(RESOURCE)
        assert wire.calls == [RESOURCE]
    await authorize(SERVER, wire, transport=wire.transport)
    async with await oauth_client.resource_client(
        SERVER, transport=wire.transport
    ) as old:
        await authorize(SERVER, wire, transport=wire.transport)
        wire.calls.clear()
        with pytest.raises(OAuthRequired):
            await old.post(RESOURCE)
        assert not wire.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("rotate", [False, True])
async def test_expired_grant_refreshes_once_and_keeps_original_expiry(
    wire: Wire,
    rotate: bool,
) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    store = GrantStore(SERVER)
    previous = store.read()
    store.save({**previous, "expires_at": 1}, previous)
    wire.token["access_token"] = "new-access"
    if rotate:
        wire.token["refresh_token"] = "new-refresh"
    else:
        wire.token.pop("refresh_token")
    wire.calls.clear()
    async with await oauth_client.resource_client(
        SERVER, transport=wire.transport
    ) as client:
        await asyncio.gather(client.get(RESOURCE), client.post(RESOURCE))
    row = store.read()
    assert row["tokens"]["refresh_token"] == (
        "new-refresh" if rotate else "synthetic-refresh"
    )
    assert row["tokens"]["access_token"] == "new-access"
    assert row["grant_id"] == previous["grant_id"]
    assert row["revision"] != previous["revision"]
    assert wire.calls == [f"{ISSUER}/token", RESOURCE, RESOURCE]
    assert wire.grant_type == "refresh_token"
    async with await oauth_client.resource_client(
        SERVER, transport=wire.transport
    ) as client:
        await client.post(RESOURCE)
    assert store.read()["expires_at"] == row["expires_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 302])
async def test_rejection_never_triggers_browser_or_registration(
    wire: Wire, status: int
) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    wire.calls.clear()
    wire.status = status
    async with await oauth_client.resource_client(
        SERVER, transport=wire.transport
    ) as client:
        for _ in range(2):
            with pytest.raises(OAuthRequired):
                await client.post(RESOURCE)
    assert wire.calls == [RESOURCE]


@pytest.mark.asyncio
async def test_wrong_target_and_modified_metadata_never_receive_bearers(
    wire: Wire,
) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    wire.calls.clear()
    for url in (
        "https://elsewhere.test",
        f"{RESOURCE}/sibling",
        f"{RESOURCE}?action=other",
    ):
        async with await oauth_client.resource_client(
            SERVER, transport=wire.transport
        ) as client:
            with pytest.raises(OAuthRequired):
                await client.post(url)
    store = GrantStore(SERVER)
    row = store.read()
    row["metadata"]["token_endpoint"] = "https://elsewhere.test/token"
    store.save({**row, "expires_at": 1}, row)
    async with await oauth_client.resource_client(
        SERVER, transport=wire.transport
    ) as client:
        with pytest.raises(OAuthRequired):
            await client.post(RESOURCE)
    assert not wire.calls


@pytest.mark.asyncio
async def test_manager_needs_auth_no_unattended_retries_or_discovery(
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = MCPClientManager([SERVER])
    assert await manager.discover() == []
    status = manager.status()["servers"]["files"]
    assert status["status"] == "needs_auth" and status["retry_in_seconds"] is None
    assert "penguin mcp login" in status["error"]
    assert not wire.calls
    await authorize(SERVER, wire, transport=wire.transport)
    wire.calls.clear()
    assert await manager.discover() == [] and not wire.calls
    await manager.close()


@pytest.mark.asyncio
async def test_sdk_transport_initializes_and_lists_without_interactive_fallback(
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await authorize(SERVER, wire, transport=wire.transport)
    wire.calls.clear()
    methods = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == RESOURCE
        assert request.headers.get("authorization") == "Bearer synthetic-access"
        rpc = json.loads(request.content)
        methods.append(rpc["method"])
        if wire.status != 200:
            return httpx.Response(wire.status)
        if rpc["method"] == "initialize":
            result = {
                "protocolVersion": rpc["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "test", "version": "1"},
            }
        elif rpc["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif rpc["method"] == "tools/list":
            result = {"tools": [{"name": "inspect", "inputSchema": {"type": "object"}}]}
        else:
            pytest.fail("No other MCP operation was requested")
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result}
        )

    factory = oauth_client.resource_client

    async def locally(server: MCPServerConfig) -> httpx.AsyncClient:
        return await factory(server, transport=httpx.MockTransport(dispatch))

    monkeypatch.setattr(oauth_client, "resource_client", locally)
    manager = MCPClientManager([replace(SERVER, startup_timeout_sec=2)])
    try:
        tools = await manager.discover()
        assert [item.raw_name for item in tools] == ["inspect"]
        assert methods == ["initialize", "notifications/initialized", "tools/list"]
        methods.clear()
        wire.status = 401
        await manager.reconnect("files")
        status = manager.status()["servers"]["files"]
        assert status["status"] == "needs_auth"
        assert not status["tools"]
        assert methods == ["initialize"]
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_only_active_operator_can_use_a_grant_even_in_nested_scopes(
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.multi import executor

    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    config = {"mcp": {"servers": {"files": SETTINGS, "other": {"command": "unused"}}}}
    default = MCPToolProvider(config)
    service = MCPService(SimpleNamespace(config=config, _mcp_provider=default))
    assert [s.name for s in service.provider().servers()] == ["other"]
    expired = asyncio.Event()

    async def after_close() -> list[str]:
        await expired.wait()
        return [s.name for s in service.provider().servers()]

    with mcp_operator_scope():
        operator = service.provider()
        assert [s.name for s in operator.servers()] == ["files", "other"]
        assert operator.status()["server_count"] == 2
        for method, key in (
            ("api_key", "owner"),
            ("anonymous", None),
            ("link_service", "key"),
        ):
            with approval_owner_scope(key), mcp_web_scope(method):
                assert all(s.oauth is None for s in service.provider().servers())
                assert not operator.enabled and not operator.servers()
                with pytest.raises(RuntimeError):
                    _ = operator.manager
        with execution_context_scope(ExecutionContext(agent_id="other")):
            assert service.provider() is default and not operator.enabled
        with monkeypatch.context() as m:
            m.setattr(executor, "current_agent_task", lambda: object())
            with execution_context_scope(ExecutionContext(agent_id="default")):
                assert service.provider() is default and not operator.enabled
        assert service.provider() is operator
        inherited = asyncio.create_task(after_close())
    expired.set()
    assert await inherited == ["other"]
    assert operator.closed and not operator.enabled
    await service.shutdown()


def test_acp_config_never_inherits_operator_oauth(tmp_path: Path) -> None:
    pytest.importorskip("acp")
    from penguin.integrations.acp.mcp import session_provider

    config = {"mcp": {"servers": {"files": SETTINGS, "other": {"command": "unused"}}}}
    with mcp_operator_scope():
        provider = session_provider([], tmp_path, config)
        assert [item.name for item in provider.configs] == ["other"]


def test_mcp_cli_login_logout_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    calls: list[Any] = []
    monkeypatch.setattr(login, "main", lambda args: calls.append(args) or 0)

    def cli(*, args: list[str], prog_name: str) -> None:
        calls.append((args, operator_access() is not None))

    monkeypatch.setitem(sys.modules, "penguin.cli.cli", SimpleNamespace(app=cli))
    assert entrypoint.main(["mcp", "login", "files"]) == 0
    assert entrypoint.main(["mcp", "logout", "files"]) == 0
    assert entrypoint.main(["mcp", "status"]) == 0
    assert entrypoint.main(["--prompt", "hello"]) == 0
    assert entrypoint.main(["config", "check"]) == 0
    assert calls == [
        ["files"],
        ["--logout", "files"],
        (["mcp", "status"], True),
        (["--prompt", "hello"], True),
        (["config", "check"], False),
    ]
    assert operator_access() is None
