"""Opaque WebSocket ticket and same-origin admission contracts across workers."""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import jwt
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from penguin.security.approval_owner import approval_owner
from penguin.web import auth_routes, routes
from penguin.web.middleware import ws_ticket
from penguin.web.middleware.auth import (
    AuthConfig,
    AuthenticationMiddleware,
    accept_websocket,
    require_websocket_auth,
    websocket_approval_owner,
)
from penguin.web.services import ticket_store
from penguin.web.services.web_admission import admission_write

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_LOCAL = "http://127.0.0.1:9000"
_WS = "ws://127.0.0.1:9000"
_PEER = ("127.0.0.1", 41000)
_TICKET = "/api/v1/auth/ws-ticket"
_LOGIN = "/api/v1/auth/session"
_CHAT = "/api/v1/chat/stream"
_EVENTS = "/api/v1/events/ws"
_TASKS = "/api/v1/tasks/stream"
_MESSAGES = "/api/v1/ws/messages"
_METRICS = "/api/v1/ws/telemetry"
_TARGETS = (_CHAT, _EVENTS, _TASKS, _MESSAGES, _METRICS)
_API = {"X-API-Key": "ticket-client-key-A"}
_SECOND = {"X-API-Key": "ticket-client-key-B"}
_SIGNER = "test-signing-key-long-enough-for-HS256"


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("USERPROFILE", "HOME", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "ticket-client-key-A,ticket-client-key-B")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "isolated-cookie-secret-for-worker")
    monkeypatch.setenv("PENGUIN_JWT_SECRET", _SIGNER)
    monkeypatch.setenv("LINK_API_KEY", "ticket-link-service-only")
    monkeypatch.delenv("PENGUIN_PUBLIC_ENDPOINTS", raising=False)


def _app(*, actual_routes: bool = False) -> FastAPI:
    app = FastAPI()
    app.state.auth_config = AuthConfig()
    app.add_middleware(AuthenticationMiddleware, config=app.state.auth_config)
    if actual_routes:
        app.include_router(routes.router)
        return app
    app.include_router(auth_routes.router)

    @app.get("/identity")
    async def identity() -> str | None:
        return approval_owner()

    async def inspect(socket: WebSocket) -> None:
        auth = await require_websocket_auth(socket)
        await accept_websocket(socket)
        await socket.send_json(
            {"method": auth["method"], "owner": websocket_approval_owner(socket, auth)}
        )
        await socket.close()

    for path in _TARGETS:
        app.add_api_websocket_route(path, inspect)
    return app


def _client(*, remote: bool = False, actual_routes: bool = False) -> TestClient:
    peer = ("192.0.2.12", 50000) if remote else _PEER
    return TestClient(_app(actual_routes=actual_routes), base_url=_LOCAL, client=peer)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with _client() as browser:
        yield browser


def _mint(
    client: TestClient,
    path: str = _CHAT,
    headers: dict[str, str] | None = None,
    *,
    base: str = _LOCAL,
) -> list[str]:
    reply = client.post(
        base + _TICKET,
        headers={"Origin": base, **(headers if headers is not None else _API)},
        json={"path": path},
    )
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    assert reply.headers["referrer-policy"] == "no-referrer"
    claim = reply.json()
    assert set(claim) == {"ticket", "protocol", "expires_in"}
    assert 1 <= claim["expires_in"] <= 30
    assert claim["protocol"] == "penguin.ws.v1"
    assert len(claim["ticket"]) == 43
    return [claim["protocol"], "penguin.ticket." + claim["ticket"]]


def _reject(
    client: TestClient,
    offers: list[str],
    *,
    url: str = _WS + _CHAT,
    code: int = 1008,
    headers: dict[str, str] | None = None,
) -> None:
    with pytest.raises(WebSocketDisconnect) as caught:
        with client.websocket_connect(url, subprotocols=offers, headers=headers or {}):
            pytest.fail("WebSocket was accepted")
    assert caught.value.code == code
    assert not any(item in caught.value.reason for item in offers if item)


@pytest.mark.parametrize("target", _TARGETS)
def test_once_across_workers_bound_to_exact_route_and_owner(
    client: TestClient, target: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    expected = client.get("/identity", headers=_API).json()
    offers = _mint(client, target)
    token = offers[1].rsplit(".", 1)[-1]
    for db in tmp_path.rglob("admission.db*"):
        data = db.read_bytes()
        assert token.encode() not in data and b"ticket-client-key" not in data
    with _client() as worker:
        with worker.websocket_connect(
            _WS + target, subprotocols=offers, headers={"Origin": _LOCAL}
        ) as socket:
            assert socket.accepted_subprotocol == "penguin.ws.v1"
            assert token not in repr(socket.extra_headers)
            assert socket.receive_json() == {"method": "api_key", "owner": expected}
    _reject(client, offers, url=_WS + target)
    assert token not in caplog.text
    assert _API["X-API-Key"] not in caplog.text


def test_same_ticket_has_exactly_one_winner(client: TestClient) -> None:
    offers = _mint(client)
    barrier = Barrier(4)

    def redeem(_: int) -> int:
        with _client() as worker:
            barrier.wait(timeout=5)
            try:
                with worker.websocket_connect(
                    _WS + _CHAT, subprotocols=offers
                ) as socket:
                    socket.receive_json()
                    return 1
            except WebSocketDisconnect as exc:
                assert exc.code == 1008
                return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(redeem, range(4))) == 1


@pytest.mark.parametrize("target", ["/", _CHAT + "?x=1", _CHAT + "/", _TICKET])
def test_only_allowlisted_socket_targets(client: TestClient, target: str) -> None:
    reply = client.post(_TICKET, json={"path": target}, headers=_API)
    assert reply.status_code == 422


def test_no_unauthorized_issuance_or_cross_origin_cookie_upgrade(
    client: TestClient,
) -> None:
    document = {"path": _CHAT}
    anonymous = client.post(_TICKET, json=document)
    assert anonymous.status_code == 401
    assert "x-penguin-auth" not in anonymous.headers
    for headers in (
        {"X-API-Key": "ticket-link-service-only"},
        {**_API, "Origin": "https://another.example"},
    ):
        assert client.post(_TICKET, json=document, headers=headers).status_code == 403
    with _client(remote=True) as remote:
        assert remote.post(_TICKET, json=document, headers=_API).status_code == 403
    assert client.post(_LOGIN, json={"token": _API["X-API-Key"]}).status_code == 200
    _reject(client, [], headers={"Origin": "http://localhost:9000"})
    _reject(client, [], headers={"Sec-Fetch-Site": "cross-site"})


@pytest.mark.parametrize("disabled", [True, False])
def test_anonymous_and_public_sockets_cannot_redeem_previous_tickets(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, disabled: bool
) -> None:
    offers = _mint(client)
    if disabled:
        monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "false")
    else:
        monkeypatch.setenv("PENGUIN_PUBLIC_ENDPOINTS", _CHAT)
    with _client() as changed:
        reply = changed.post(_TICKET, json={"path": _CHAT}, headers=_API)
        assert reply.status_code == (401 if disabled else 403)
        assert reply.headers.get("x-penguin-auth") == ("disabled" if disabled else None)
        _reject(changed, offers)


def test_ticket_authority_never_enters_the_url_and_cannot_cross_origins(
    client: TestClient,
) -> None:
    offers = _mint(client)
    _reject(client, offers, url=_WS + _EVENTS)
    _reject(client, offers)
    _reject(client, _mint(client), url="ws://127.0.0.1:9010" + _CHAT)
    _reject(client, _mint(client), headers={"Origin": "https://other.example"})
    _reject(client, _mint(client), headers=_SECOND)
    _reject(
        client, _mint(client), headers={"X-Link-API-Key": "ticket-link-service-only"}
    )
    _reject(client, [], url=_WS + _CHAT + "?ticket=not-a-real-ticket")
    origin = "https://penguin.example"
    with _client(remote=True) as remote:
        offers = _mint(remote, base=origin)
        with remote.websocket_connect(
            "wss://penguin.example" + _CHAT,
            subprotocols=offers,
            headers={"Origin": origin},
        ) as socket:
            assert socket.receive_json()["method"] == "api_key"


def test_cookie_preserves_owner_and_never_rescues_a_bad_offer(
    client: TestClient,
) -> None:
    assert client.post(_LOGIN, json={"token": _API["X-API-Key"]}).status_code == 200
    expected = client.get("/identity").json()
    offers = _mint(client, headers={})
    for malformed in (
        offers[:1],
        offers[1:],
        list(reversed(offers)),
        [*offers, offers[1]],
        ["penguin.ws.v1", "penguin.ticket.invalid"],
        ["penguin.ws.v1", "penguin.ticket." + "0" * 43],
    ):
        _reject(client, malformed)
    with client.websocket_connect(_WS + _CHAT, subprotocols=offers) as socket:
        assert socket.receive_json() == {"method": "session", "owner": expected}
    _reject(client, offers)
    pending = _mint(client, headers={})
    assert client.post(_LOGIN, json={"token": _SECOND["X-API-Key"]}).status_code == 200
    _reject(client, pending)
    with client.websocket_connect(_WS + _CHAT, headers={"Origin": _LOCAL}) as legacy:
        assert legacy.accepted_subprotocol is None
        assert legacy.receive_json()["owner"] != expected
    before_logout = _mint(client, headers={})
    assert client.post("/api/v1/auth/logout").status_code == 200
    _reject(client, before_logout)


@pytest.mark.parametrize("change", ["expired", "clock_back", "revoked", "tampered"])
def test_expiry_revocation_and_corruption_are_terminal(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    now = int(time.time())
    monkeypatch.setattr(ws_ticket, "time", SimpleNamespace(time=lambda: now))
    offers = _mint(client)
    if change == "expired":
        now += 30
    elif change == "clock_back":
        now -= 1
    elif change == "revoked":
        client.app.state.auth_config.api_keys = {_SECOND["X-API-Key"]}
    else:
        with admission_write() as db:
            original = db.execute("SELECT grant FROM websocket_tickets").fetchone()[0]
            seal, body = original.split(".", 1)
            values = json.loads(body)
            values["expires"] += 1
            db.execute(
                "UPDATE websocket_tickets SET grant = ?",
                (seal + "." + json.dumps(values),),
            )
    _reject(client, offers)
    _reject(client, offers)


def test_jwt_cannot_outlive_original_credential_or_signing_secret(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    monkeypatch.setattr(ws_ticket, "time", SimpleNamespace(time=lambda: now))
    token = jwt.encode({"sub": "private-claim", "exp": now + 10}, _SIGNER, "HS256")
    headers = {"Authorization": "Bearer " + token}
    expected = client.get("/identity", headers=headers).json()
    offers = _mint(client, headers=headers)
    pending = _mint(client, headers=headers)
    changed = _mint(client, headers=headers)
    with admission_write() as db:
        stored = str(db.execute("SELECT * FROM websocket_tickets").fetchall())
        assert token not in stored and "private-claim" not in stored
    with client.websocket_connect(_WS + _CHAT, subprotocols=offers) as socket:
        assert socket.receive_json() == {"method": "jwt", "owner": expected}
    now += 10
    _reject(client, pending)
    now -= 10
    client.app.state.auth_config.jwt_secret = "replacement-private-secret"
    _reject(client, changed)


def test_startup_authority_must_stay_on_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_API_KEYS")
    monkeypatch.setenv("PENGUIN_AUTH_STARTUP_TOKEN", "private-startup-token")
    key = {"X-API-Key": "private-startup-token"}
    with _client() as local, _client(remote=True) as remote:
        offers = _mint(local, headers=key, base="https://penguin.example")
        _reject(remote, offers, url="wss://penguin.example" + _CHAT)
        pending = _mint(local, headers=key)
        monkeypatch.setenv("PENGUIN_AUTH_STARTUP_TOKEN", "changed-startup-token")
        _reject(local, pending)


def test_ticket_store_is_bounded_and_unavailable_state_fails_closed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_store, "_PER_OWNER", 1)
    offers = _mint(client)
    reply = client.post(_TICKET, json={"path": _CHAT}, headers=_API)
    assert reply.status_code == 503
    _mint(client, headers=_SECOND)
    monkeypatch.setenv("APPDATA", "relative")
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    _reject(client, offers, code=1013)
    assert client.post(_TICKET, json={"path": _CHAT}, headers=_API).status_code == 503


@pytest.mark.parametrize("target", _TARGETS)
def test_actual_route_accepts_only_the_public_protocol(target: str) -> None:
    core = SimpleNamespace(
        conversation_manager=SimpleNamespace(current_agent_id=None),
        get_telemetry_summary=AsyncMock(return_value={"online": True}),
    )
    with _client(actual_routes=True) as browser:
        browser.app.dependency_overrides[routes.get_core] = lambda: core
        offers = _mint(browser, target)
        with browser.websocket_connect(_WS + target, subprotocols=offers) as socket:
            assert socket.accepted_subprotocol == "penguin.ws.v1"
            if target == _METRICS:
                assert socket.receive_json() == {"online": True}
