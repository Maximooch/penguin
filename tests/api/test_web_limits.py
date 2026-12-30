"""Deterministic HTTP, SSE and WebSocket admission across credentials and workers."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import jwt
import pytest
from fastapi import APIRouter, FastAPI, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from penguin.web.auth_routes import router as auth_router
from penguin.web.middleware.auth import (
    AuthConfig,
    AuthenticationMiddleware,
    accept_websocket,
    require_websocket_auth,
)
from penguin.web.middleware.web_limits import WebLimits, allow_chat_turn
from penguin.web.services import quota_store, web_redis
from penguin.web.services.quota_store import Bucket, attempt
from penguin.web.services.telemetry import telemetry_interval
from penguin.web.services.web_admission import AdmissionUnavailable, admission_write

if TYPE_CHECKING:
    from pathlib import Path

_A = {"X-API-Key": "operator-one-private-credential"}
_B = {"X-API-Key": "operator-two-private-credential"}
_BAD = {"X-API-Key": "unknown-private-credential"}
_BASE = "http://127.0.0.1:9000"
_CHAT = "/api/v1/chat/stream"
_SOCKET = "ws://127.0.0.1:9000" + _CHAT
_TICKET = "/api/v1/auth/ws-ticket"
_LOGIN = "/api/v1/auth/session"
_JWT_SECRET = "synthetic-issuer-secret-for-limit-tests"
_PEER = "127.0.0.1"


@pytest.fixture(autouse=True)
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for key in list(os.environ):
        if key.startswith(
            ("PENGUIN_WEB_RATE_", "PENGUIN_WEB_QUOTA_", "PENGUIN_WEB_REDIS_")
        ):
            monkeypatch.delenv(key)
    for key in ("APPDATA", "XDG_CONFIG_HOME", "HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", _A["X-API-Key"] + "," + _B["X-API-Key"])
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "synthetic-session-secret-for-limits")
    monkeypatch.setenv("PENGUIN_JWT_SECRET", _JWT_SECRET)
    monkeypatch.setenv("PENGUIN_A2A_API_KEY", "a2a-service-secret")
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    monkeypatch.delenv("PENGUIN_PUBLIC_ENDPOINTS", raising=False)
    moment = SimpleNamespace(now=125)
    monkeypatch.setattr(quota_store, "time", SimpleNamespace(time=lambda: moment.now))
    return moment


def _client(peer: str = _PEER) -> TestClient:
    app = FastAPI()
    app.state.auth_config = AuthConfig()
    app.state.executed = []
    app.add_middleware(AuthenticationMiddleware, config=app.state.auth_config)
    app.include_router(auth_router)
    router = APIRouter(prefix="/api/v1")

    @router.get("/items/{item}")
    @router.post("/items/{item}")
    def item(item: str) -> str:
        app.state.executed.append(item)
        return item

    @app.get("/api/v1/health")
    @app.get("/a2a/ping")
    @app.get("/other")
    @app.get("/last")
    @app.post("/api/v1/specs/parse")
    def ok() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/events")
    async def events() -> StreamingResponse:
        async def stream():
            for line in ("a", "b", "c"):
                yield f"data: {line}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.websocket(_CHAT)
    async def chat(socket: WebSocket) -> None:
        await require_websocket_auth(socket)
        await accept_websocket(socket)
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect" or not await allow_chat_turn(
                socket
            ):
                return
            app.state.executed.append(message["text"])
            await socket.send_json({"event": "token"})
            await socket.send_json({"event": "complete"})

    group = APIRouter()
    group.include_router(router)
    app.include_router(group)
    app.include_router(group, prefix="/mirror")
    return TestClient(app, base_url=_BASE, client=(peer, 35001))


def _limited(reply: Any, wait: int) -> None:
    assert reply.status_code == 429, reply.text
    assert reply.headers["retry-after"] == str(wait)
    assert reply.headers["cache-control"] == "no-store"
    assert reply.json()["detail"]["error"]["code"] == "RATE_LIMITED"
    assert reply.json()["detail"]["error"]["retry_after"] == wait


def test_default_is_sixty_failures_without_a_shared_proxy_lockout(
    clock: SimpleNamespace,
) -> None:
    with _client() as browser, _client() as worker:
        for _ in range(60):
            assert browser.get("/other", headers=_BAD).status_code == 401
        _limited(worker.get("/other", headers=_BAD), 55)
        assert worker.get("/other", headers=_A).status_code == 200
        assert worker.post(_LOGIN, json={"token": _A["X-API-Key"]}).status_code == 200
        assert worker.get("/other").status_code == 200
        clock.now = 180
        assert browser.get("/other", headers=_BAD).status_code == 401


def test_one_peer_failure_budget_across_auth_surfaces_and_no_forwarded_header_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_AUTH_PER_MINUTE", "2")
    with _client() as browser, _client("192.0.2.10") as another:
        assert browser.post(_LOGIN, json={"token": "invalid"}).status_code == 401
        with pytest.raises(WebSocketDisconnect) as denied:
            with browser.websocket_connect(_SOCKET):
                pytest.fail("Missing credentials")
        assert denied.value.code == 1008
        _limited(browser.get("/a2a/ping"), 55)
        _limited(browser.get("/other", headers={"X-Forwarded-For": "192.0.2.10"}), 55)
        _limited(browser.post(_LOGIN, json={"token": "invalid"}), 55)
        assert another.get("/other", headers=_BAD).status_code == 401
        with pytest.raises(WebSocketDisconnect) as blocked:
            with browser.websocket_connect(_SOCKET):
                pytest.fail("Exhausted the failed attempt budget")
        assert blocked.value.code == 1013
        with browser.websocket_connect(_SOCKET, headers=_A.copy()):
            pass


def test_browser_preflight_does_not_count_as_a_login_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.web.app import create_app

    origin = "https://console.example.org"
    monkeypatch.setenv("PENGUIN_CORS_ORIGINS", origin)
    monkeypatch.setenv("PENGUIN_WEB_RATE_AUTH_PER_MINUTE", "1")
    # Do not start provider or runtime initialization in this middleware check.
    application = create_app()
    browser = TestClient(application, base_url=_BASE)
    path = "/api/v1/specs/parse"
    headers = {"Origin": origin, "Access-Control-Request-Method": "POST"}
    try:
        assert browser.options(path, headers=headers).is_success
        headers["Origin"] = "https://other.example.org"
        assert browser.options(path, headers=headers).status_code == 400
        assert browser.post(path, headers=_BAD).status_code == 401
        denied = browser.post(path, headers={**_BAD, "Origin": origin})
        _limited(denied, 55)
        assert denied.headers["access-control-allow-origin"] == origin
        assert "Retry-After" in denied.headers["access-control-expose-headers"]
        assert application.state.startup.phase == "idle"
    finally:
        browser.close()


def test_credential_and_cookie_share_quota_across_workers_and_utc_windows(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_USER_PER_MINUTE", "2")
    monkeypatch.setenv("PENGUIN_WEB_QUOTA_USER_PER_DAY", "3")
    with _client() as a, _client() as worker:
        assert a.get("/other", headers=_A).status_code == 200
        assert worker.post(_LOGIN, json={"token": _A["X-API-Key"]}).is_success
        assert worker.get("/other").status_code == 200
        _limited(a.get("/last", headers=_A), 55)
        _limited(worker.get("/other"), 55)
        assert a.get("/last", headers=_B).status_code == 200
        assert worker.get("/api/v1/health").status_code == 200
        assert worker.post("/api/v1/auth/logout").status_code == 200
        clock.now = 180
        assert a.get("/other", headers=_A).status_code == 200
        _limited(a.get("/last", headers=_A), 86400 - 180)
        clock.now = 86400
        assert a.get("/other", headers=_A).status_code == 200


def test_per_method_and_template_charges_all_or_no_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_USER_PER_MINUTE", "2")
    monkeypatch.setenv("PENGUIN_WEB_RATE_ROUTE_PER_MINUTE", "1")
    with _client() as browser:
        path = "/api/v1/items/"
        assert browser.get(path + "private-resource", headers=_A).is_success
        _limited(browser.get(path + "alias?new=1", headers=_A), 55)
        assert browser.post(path + "only-other-slot", headers=_A).is_success
        _limited(browser.get("/other", headers=_A), 55)
        assert browser.get(path + "another-user", headers=_B).is_success
        assert browser.app.state.executed == [
            "private-resource",
            "only-other-slot",
            "another-user",
        ]
    [store] = tmp_path.rglob("admission.db")
    raw = store.read_bytes()
    for private in (_A["X-API-Key"], "private-resource", "/api/v1/items", _PEER):
        assert private.encode() not in raw


def test_nested_route_prefixes_are_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_ROUTE_PER_MINUTE", "1")
    with _client() as browser:
        for prefix in ("", "/mirror"):
            assert browser.get(prefix + "/api/v1/items/one", headers=_A).is_success
            _limited(browser.get(prefix + "/api/v1/items/two", headers=_A), 55)


@pytest.fixture
def shared_redis(monkeypatch: pytest.MonkeyPatch) -> Any:
    pytest.importorskip("lupa")
    fakeredis = pytest.importorskip("fakeredis")
    server = fakeredis.FakeServer()
    monkeypatch.setenv("PENGUIN_WEB_REDIS_URL", "redis://localhost")
    monkeypatch.setenv("PENGUIN_WEB_REDIS_SCOPE", "deployment")
    monkeypatch.setattr(
        web_redis, "_connect", lambda settings: fakeredis.FakeRedis(server=server)
    )
    return fakeredis.FakeRedis(server=server)


def test_redis_budgets_are_shared_by_deployment(
    shared_redis: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_QUOTA_USER_PER_DAY", "2")
    monkeypatch.setenv("PENGUIN_WEB_QUOTA_ROUTE_PER_DAY", "1")
    path = "/api/v1/items/"
    with _client() as first:
        assert first.get(path + "private-resource", headers=_A).is_success
    monkeypatch.setenv("APPDATA", str(tmp_path / "worker"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "worker"))
    with _client() as second:
        denied = second.get(path + "another", headers=_A)
        assert denied.status_code == 429
        assert 1 <= int(denied.headers["retry-after"]) <= 86400
        assert second.get("/other", headers=_A).is_success
        assert second.get("/last", headers=_A).status_code == 429
        assert second.get(path + "another", headers=_B).is_success
    monkeypatch.setenv("PENGUIN_WEB_REDIS_SCOPE", "other-deployment")
    with _client() as separate:
        assert separate.get(path + "private-resource", headers=_A).is_success
    assert not list(tmp_path.rglob("admission.db"))
    keys = shared_redis.keys()
    assert len(keys) == 7
    for key in keys:
        assert 0 <= shared_redis.ttl(key) <= 86400
        assert b"private" not in key and b"/items" not in key
        assert b"operator" not in key and b"deployment" not in key


def test_redis_race_and_corrupted_counters_fail_closed(shared_redis: Any) -> None:
    a, b = web_redis.configured_redis(), web_redis.configured_redis()
    assert a is not None and b is not None
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(
                pool.map(
                    lambda i: attempt((Bucket("stable", 86400, 4),), a if i % 2 else b),
                    range(12),
                )
            )
        assert outcomes.count(0) == 4
        [key] = shared_redis.keys()
        assert shared_redis.get(key) == b"4"
        shared_redis.set(key, "invalid")
        with pytest.raises(AdmissionUnavailable):
            attempt((Bucket("fresh", 86400, 1), Bucket("stable", 86400, 4)), a)
        assert shared_redis.keys() == [key]
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("method", ["jwt", "link", "a2a", "anonymous"])
def test_service_and_signed_subject_identities_are_stable_per_request(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_QUOTA_ROUTE_PER_DAY", "1")
    if method == "anonymous":
        monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "false")
    with _client() as browser:

        def call(index: int) -> Any:
            if method == "link":
                return browser.post(
                    "/api/v1/specs/parse",
                    headers={"X-Link-API-Key": "link-service-secret"},
                )
            if method == "a2a":
                return browser.get(
                    "/a2a/ping", headers={"Authorization": "Bearer a2a-service-secret"}
                )
            if method == "jwt":
                token = jwt.encode(
                    {"sub": "user", "jti": str(index)}, _JWT_SECRET, "HS256"
                )
                return browser.get(
                    "/other", headers={"Authorization": f"Bearer {token}"}
                )
            return browser.get(
                "/other", headers={"X-Forwarded-For": f"192.0.2.{index}"}
            )

        assert call(1).is_success
        _limited(call(2), 86400 - 125)


def test_sse_is_one_request_and_not_one_charge_per_fragment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_USER_PER_MINUTE", "1")
    with _client() as browser:
        response = browser.get("/events", headers=_A)
        assert response.text == "data: a\n\ndata: b\n\ndata: c\n\n"
        _limited(browser.get("/events", headers=_A), 55)


@pytest.mark.parametrize("use_ticket", [False, True])
def test_socket_upgrade_prepays_one_turn_and_streams_are_not_charged(
    monkeypatch: pytest.MonkeyPatch, use_ticket: bool
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_ROUTE_PER_MINUTE", "2")
    with _client() as browser:
        offers = None
        headers = _A.copy()
        if use_ticket:
            claim = browser.post(_TICKET, headers=headers, json={"path": _CHAT}).json()
            offers = [claim["protocol"], "penguin.ticket." + claim["ticket"]]
            headers = {}
        with browser.websocket_connect(
            _SOCKET, headers=headers, subprotocols=offers
        ) as socket:
            for text in ("first", "second"):
                socket.send_text(text)
                assert socket.receive_json()["event"] == "token"
                assert socket.receive_json()["event"] == "complete"
            socket.send_text("denied")
            final = socket.receive_json()
            assert final["event"] == "error" and final["data"]["retry_after"] == 55
            assert socket.receive()["code"] == 1013
        assert browser.app.state.executed == ["first", "second"]
        with pytest.raises(WebSocketDisconnect) as blocked:
            with browser.websocket_connect(_SOCKET, headers=_A.copy()):
                pytest.fail("No fresh allowance for a replacement socket")
        assert blocked.value.code == 1013


def test_jwt_renewal_cannot_reset_ticket_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENGUIN_WEB_QUOTA_ROUTE_PER_DAY", "1")
    with _client() as browser:

        def signed(index: int) -> dict[str, str]:
            token = jwt.encode({"sub": "same", "n": index}, _JWT_SECRET, "HS256")
            return {"Authorization": f"Bearer {token}"}

        reply = browser.post(_TICKET, headers=signed(1), json={"path": _CHAT}).json()
        offers = [reply["protocol"], "penguin.ticket." + reply["ticket"]]
        with browser.websocket_connect(_SOCKET, subprotocols=offers):
            pass
        with pytest.raises(WebSocketDisconnect) as blocked:
            with browser.websocket_connect(_SOCKET, headers=signed(2)):
                pytest.fail("Same JWT subject needs a shared budget")
        assert blocked.value.code == 1013


def test_storage_failure_rejects_metered_calls_and_still_serves_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_QUOTA_USER_PER_DAY", "1")
    monkeypatch.setenv("PENGUIN_WEB_REDIS_SCOPE", "deployment")
    monkeypatch.setenv("PENGUIN_WEB_REDIS_URL", "redis://host.example")
    with _client() as browser:
        denied = browser.get("/api/v1/items/private", headers=_A)
        assert denied.status_code == 503
        assert denied.headers["retry-after"] == "1"
        assert browser.app.state.executed == []
        assert browser.get("/api/v1/health").is_success


def test_disabled_limits_open_no_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_AUTH_PER_MINUTE", "0")
    with _client() as browser:
        assert browser.get("/other", headers=_BAD).status_code == 401
        assert browser.get("/other", headers=_A).is_success
    assert not list(tmp_path.rglob("admission.db"))


def test_concurrent_admission_is_atomic_and_rollback_never_restores_budget(
    monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace
) -> None:
    bucket = Bucket("test", 60, 4)
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: attempt((bucket,), None), range(12)))
    assert outcomes.count(0) == 4 and outcomes.count(55) == 8
    clock.now = 61
    assert attempt((bucket,), None) == 119
    monkeypatch.setattr(quota_store, "_MAX_LOCAL_COUNTERS", 1)
    with pytest.raises(AdmissionUnavailable):
        attempt((Bucket("new", 60, 1),), None)
    clock.now = 180
    assert attempt((Bucket("new", 60, 1),), None) == 0
    with admission_write() as db:
        db.execute("UPDATE request_limits SET used=-1")
    with pytest.raises(AdmissionUnavailable):
        attempt((Bucket("new", 60, 1),), None)


@pytest.mark.parametrize("value", ["-1", "NaN", "1.2", "", "false", "1000000001"])
def test_invalid_operator_values_do_not_disable_limits(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PENGUIN_WEB_RATE_AUTH_PER_MINUTE", value)
    with pytest.raises(ValueError, match="PENGUIN_WEB_RATE_AUTH_PER_MINUTE"):
        WebLimits()


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, 2),
        ("bad", 2),
        ("NaN", 2),
        ("-Infinity", 2),
        ("-1", 0.5),
        ("0", 0.5),
        ("0.75", 0.75),
        ("90", 60),
    ],
)
def test_telemetry_interval_is_finite_and_bounded(
    value: str | None, expected: float
) -> None:
    assert telemetry_interval(value) == expected
