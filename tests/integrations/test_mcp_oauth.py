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
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from penguin.config_mcp import filter_project_mcp
from penguin.integrations.mcp import login
from penguin.integrations.mcp.config import MCPServerConfig
from penguin.integrations.mcp.oauth_config import OAuthConfig, OAuthRequired
from tests.multi.responses_wire import block_network

if TYPE_CHECKING:
    from pathlib import Path

pytest.importorskip("mcp.client.auth.oauth2")
from penguin.integrations.mcp import oauth_storage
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
