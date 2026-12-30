"""Permission transport and ownership tests using only in-process requests."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.security.approval import ApprovalManager, ApprovalStatus
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.security.session_access import get_session_access, set_session_access
from penguin.security.tool_approval import wait_for_tool_approval
from penguin.web import routes
from penguin.web.middleware.auth import (
    AuthConfig,
    AuthenticationMiddleware,
    create_session_token,
)
from penguin.web.services.permission_replies import (
    PermissionReplyRefused,
    resolve_permission_reply,
)
from penguin.web.sse_events import events_sse
from tests.api.test_permission_reply_surfaces import _request, approvals  # noqa: F401
from tests.api.test_sse_and_status_scoping import _parse_sse
from tests.api.test_sse_lag_recovery import _core
from tests.web.test_chat_stream_websocket import (
    _DISCONNECT,
    _Core,
    _ServerSocket,
    connect,  # noqa: F401
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("approvals")
_KEY_A = "same-prefix-A"
_KEY_B = "same-prefix-B"
_A = {"X-API-Key": _KEY_A}
_B = {"X-API-Key": _KEY_B}


@pytest.fixture
def manager(approvals: Any) -> ApprovalManager:  # noqa: F811
    return approvals[0]


@pytest.fixture
def app_config(monkeypatch: pytest.MonkeyPatch) -> AuthConfig:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", f"{_KEY_A},{_KEY_B}")
    monkeypatch.setenv("PENGUIN_JWT_SECRET", "a" * 48)
    monkeypatch.delenv("PENGUIN_SESSION_SECRET", raising=False)
    monkeypatch.delenv("PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION", raising=False)
    return AuthConfig()


@pytest.fixture
def client(app_config: AuthConfig, manager: ApprovalManager) -> TestClient:
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=app_config)
    app.include_router(routes.router)

    @app.post("/ask")
    async def ask() -> str:
        request = await asyncio.to_thread(_request, manager)
        return request.id

    @app.get("/check")
    async def check() -> bool:
        return manager.check_pre_approved("filesystem.write", "notes.txt", "s1")

    return TestClient(app, base_url="https://testserver")


@pytest.mark.parametrize(
    "endpoint,body",
    [
        ("permission/{}/reply", {"reply": "always"}),
        ("approvals/{}/approve", {"scope": "session"}),
        ("approvals/{}/deny", {}),
    ],
)
def test_all_surfaces_reject_foreign_owners_even_with_real_ids(
    client: TestClient, endpoint: str, body: dict[str, str]
) -> None:
    prompt = client.post("/ask", headers=_A).json()
    url = "/api/v1/" + endpoint.format(prompt)
    for claims in ({}, {"sessionID": "s1"}, {"session_id": "s1"}):
        assert client.post(url, headers=_B, json=body | claims).status_code == 404
    assert client.get("/permission", headers=_B).json() == []
    assert client.get("/api/v1/approvals", headers=_B).json()["pending"] == []
    assert client.get(f"/api/v1/approvals/{prompt}", headers=_B).status_code == 404
    assert client.post(url, headers=_A, json=body).status_code == 200
    assert client.post(url, headers=_A, json=body).status_code == 409
    details = client.get(f"/api/v1/approvals/{prompt}", headers=_A).json()
    assert "owner" not in details and _KEY_A not in str(details)
    assert details["status"] == ("approved" if body else "denied")
    assert client.get("/check", headers=_B).json() is False
    grants = "/api/v1/approvals/session/s1"
    assert client.get(grants, headers=_B).json()["count"] == 0
    client.delete(grants, headers=_B).raise_for_status()
    assert client.get("/check", headers=_A).json() is bool(body)
    assert approval_owner() is None


def test_no_credential_or_tool_argument_in_approval_logs(
    manager: ApprovalManager, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="penguin.security.approval")
    with approval_owner_scope("private-approval-identity"):
        prompt = manager.create_request("read", "read", "sensitive-target", "ask", "s1")
        resolve_permission_reply(
            manager, prompt.id, scope="pattern", pattern="private-*"
        )
        assert "owner" not in prompt.to_dict()
        assert "private-approval-identity" not in repr(prompt)
    assert "private-" not in caplog.text and "sensitive-target" not in caplog.text


def test_cookie_inherits_only_its_key_and_loses_access_on_key_rotation(
    client: TestClient, app_config: AuthConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = client.post("/ask", headers=_A).json()
    path = f"/api/v1/approvals/{prompt}"
    client.post("/api/v1/auth/session", json={"token": _KEY_A}).raise_for_status()
    cookie = client.cookies[app_config.session_cookie_name]
    assert client.get(path).status_code == 200
    assert client.get(path, headers=_B).status_code == 404
    monkeypatch.setenv("PENGUIN_API_KEYS", _KEY_B)
    app_config.reload_from_env()
    assert client.get(path, headers=_A).status_code == 401
    assert client.post(path + "/approve").status_code == 401
    assert (
        client.get(path, headers={"Authorization": f"Bearer {cookie}"}).status_code
        == 401
    )
    assert client.get(path, headers=_B).status_code == 404


def test_legacy_cookie_requires_new_login_and_bearer_is_not_a_session(
    client: TestClient, app_config: AuthConfig
) -> None:
    cookie = create_session_token(
        "api_client",
        auth_method="api_key",
        config=app_config,
        metadata={"key_prefix": _KEY_A[:8] + "..."},
    )
    client.cookies.set(app_config.session_cookie_name, cookie)
    assert client.get("/permission").status_code == 401
    auth = AuthenticationMiddleware(FastAPI(), config=app_config)
    headers = [
        {"Authorization": "Bearer " + auth.create_jwt("same", {"tenant_id": tenant})}
        for tenant in ("A", "B")
    ]
    prompt = client.post("/ask", headers=headers[0]).json()
    path = f"/api/v1/approvals/{prompt}/deny"
    assert client.post(path, headers=headers[1]).status_code == 404
    assert client.post(path, headers=headers[0]).status_code == 200


@pytest.mark.parametrize(
    "endpoint,body",
    [
        ("permission/{}/reply", {"reply": "once"}),
        ("approvals/{}/approve", {"scope": "once"}),
        ("approvals/{}/deny", {}),
    ],
)
def test_session_claims_must_all_agree(
    client: TestClient,
    endpoint: str,
    body: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt = client.post("/ask", headers=_A).json()
    path = "/api/v1/" + endpoint.format(prompt)
    monkeypatch.setenv("PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION", "true")
    assert client.post(path, headers=_A, json=body).status_code == 400
    conflict = body | {"sessionID": "s1", "session_id": "s2"}
    assert client.post(path, headers=_A, json=conflict).status_code == 403
    headers = _A | {"X-Penguin-Session-Id": "foreign"}
    assert (
        client.post(path, headers=headers, json=body | {"sessionID": "s1"}).status_code
        == 403
    )
    repeated = [
        ("X-API-Key", _KEY_A),
        ("X-Penguin-Session-Id", "s1"),
        ("X-Penguin-Session-Id", "foreign"),
    ]
    assert client.post(path, headers=repeated, json=body).status_code == 403
    matching = body | {"sessionID": "s1", "session_id": "s1"}
    assert client.post(path, headers=_A, json=matching).status_code == 200


@pytest.mark.parametrize("choice", [{"reply": "always"}, {"scope": "session"}])
def test_remembered_targets_are_literal_unless_glob_explicit(
    manager: ApprovalManager, choice: dict[str, str]
) -> None:
    def create() -> str:
        return manager.create_request("read", "read", "[a]*.txt", "ask", "s1").id

    resolve_permission_reply(manager, create(), "s1", **choice)
    assert manager.check_pre_approved("read", "[a]*.txt", "s1")
    assert not manager.check_pre_approved("read", "a.txt", "s1")
    prompt = create()
    for invalid in ({"scope": "pattern"}, {"scope": "once", "pattern": "*.txt"}):
        with pytest.raises(PermissionReplyRefused) as refused:
            resolve_permission_reply(manager, prompt, **invalid)
        assert refused.value.status_code == 400
    resolve_permission_reply(manager, prompt, scope="pattern", pattern="[a]*.txt")
    assert manager.check_pre_approved("read", "a.txt", "s1")


def test_no_cross_owner_full_access_or_preapproval(manager: ApprovalManager) -> None:
    with approval_owner_scope("first"):
        set_session_access("s1", "full_access")
        try:
            manager.pre_approve("read")
            with approval_owner_scope("second"):
                assert get_session_access("s1") == "workspace"
                assert not manager.check_pre_approved("read", "target")
                set_session_access("s1", "workspace")
            assert get_session_access("s1") == "full_access"
            assert manager.check_pre_approved("read", "target")
        finally:
            set_session_access("s1", "workspace")


def test_terminal_approval_and_rejection_race(manager: ApprovalManager) -> None:
    prompt = _request(manager)
    seen = []
    manager.on_request_resolved(lambda request: seen.append(request.status))
    start = Barrier(2)

    def decide(reply: str) -> int:
        start.wait(timeout=2)
        try:
            resolve_permission_reply(
                manager, prompt.id, reply=reply, message="declined"
            )
        except PermissionReplyRefused as exc:
            return exc.status_code
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(decide, ["always", "reject"])) == [200, 409]
    assert seen == [prompt.status]
    if prompt.status is ApprovalStatus.APPROVED:
        assert "message" not in prompt.context
        assert len(manager.get_session_approvals("s1")) == 1
    else:
        assert prompt.context["message"] == "declined"
        assert not manager.get_session_approvals("s1")


@pytest.mark.parametrize("reply", ["once", "reject"])
def test_expiry_wins_against_late_decision(
    manager: ApprovalManager, reply: str
) -> None:
    prompt = _request(manager)
    prompt.expires_at = datetime.utcnow() - timedelta(seconds=1)
    with pytest.raises(PermissionReplyRefused) as refused:
        resolve_permission_reply(manager, prompt.id, reply=reply, message="late")
    assert refused.value.status_code == 409
    assert prompt.status is ApprovalStatus.EXPIRED
    assert "message" not in prompt.context


@pytest.mark.asyncio
async def test_websocket_disconnect_cancels_exact_authenticated_prompt(
    connect: Any,  # noqa: F811
    client: TestClient,
    manager: ApprovalManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del connect
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    created = asyncio.get_running_loop().create_future()
    other = _request(manager)

    async def process(**kwargs: Any) -> dict[str, Any]:
        prompt = _request(manager)
        created.set_result(prompt)
        await wait_for_tool_approval({"approval_id": prompt.id})
        raise AssertionError("Expected cancellation")

    socket = _ServerSocket()
    socket.headers = _A
    socket.state = SimpleNamespace()
    handler = asyncio.create_task(routes.stream_chat(socket, core=_Core(process)))
    try:
        await socket.inbox.put({"text": "wait", "session_id": "s1"})
        prompt = await asyncio.wait_for(created, 3)
        path = f"/api/v1/approvals/{prompt.id}"
        assert client.get(path, headers=_A).status_code == 200
        assert client.post(path + "/approve", headers=_B).status_code == 404
        await socket.inbox.put(_DISCONNECT)
        await asyncio.wait_for(handler, 3)
        assert prompt.status is ApprovalStatus.DENIED
        assert client.post(path + "/approve", headers=_A).status_code == 409
        assert other.status is ApprovalStatus.PENDING
    finally:
        handler.cancel()
        await asyncio.gather(handler, return_exceptions=True)


@pytest.mark.asyncio
async def test_link_executions_are_isolated_even_with_web_auth_off(
    manager: ApprovalManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.api.test_opencode_provider_routes import _api_request

    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "false")
    monkeypatch.setenv("LINK_API_KEY", "link-assignment")
    requests = []

    async def admit(*args: Any, **kwargs: Any) -> None:
        assert kwargs["link_authenticated"]
        assert not manager.get_pending("s1")
        requests.append(_request(manager))

    monkeypatch.setattr(routes.session_admission, "admit_chat", admit)
    for _ in range(2):
        await routes.handle_chat_message(
            routes.MessageRequest(text="assignment", approval_policy={"shell": "deny"}),
            core=SimpleNamespace(),
            http_request=_api_request(api_key="link-assignment"),
        )
    assert requests[0].owner != requests[1].owner
    for prompt in requests:
        assert manager.get_request(prompt.id) is None
        assert manager.approve(prompt.id) is None
        assert manager.deny(prompt.id) is None


@pytest.mark.asyncio
async def test_sse_permission_events_filter_live_and_replay_by_subscriber(
    tmp_path: Path,
    manager: ApprovalManager,
) -> None:
    core = _core(tmp_path)

    async def stream(cursor: str | None = None) -> Any:
        with approval_owner_scope("first"):
            response = await events_sse(
                session_id="s1",
                conversation_id=None,
                agent_id=None,
                directory=None,
                last_event_id=cursor,
            )
        iterator = response.body_iterator
        assert _parse_sse(await anext(iterator))["type"] == "server.connected"
        return iterator

    async def read(iterator: Any) -> dict[str, Any]:
        return _parse_sse(await asyncio.wait_for(anext(iterator), timeout=2))

    async def emit(event: str, **fields: Any) -> None:
        await core.event_bus.emit(
            "opencode_event",
            {"type": event, "properties": {"sessionID": "s1", **fields}},
        )

    live = await stream()
    await emit("session.idle")
    cursor = (await read(live))["id"]
    for owner in ("second", "first"):
        with approval_owner_scope(owner):
            prompt = _request(manager)
            await emit("permission.asked", id=prompt.id)
            manager.deny(prompt.id)
            await emit("permission.replied", requestID=prompt.id)
    await emit("session.idle")

    assert (await read(live))["properties"]["id"] == prompt.id
    assert (await read(live))["properties"]["requestID"] == prompt.id
    assert (await read(live))["type"] == "session.idle"
    await live.aclose()
    replay = await stream(cursor)
    assert (await read(replay))["properties"]["id"] == prompt.id
    assert (await read(replay))["properties"]["requestID"] == prompt.id
    assert (await read(replay))["type"] == "session.idle"
    await replay.aclose()
