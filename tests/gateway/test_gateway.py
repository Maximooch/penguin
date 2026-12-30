"""HTTP, JSON-RPC and activity contracts against an in-process ASGI gateway."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from penguin.gateway.channels import DeliveryConfig, ScheduledResult
from penguin.gateway.jobs import JobStore, ScheduledJob
from penguin.system.bootstrap import WorkspaceBootstrap
from penguin.system.execution_context import get_current_execution_context
from penguin.system.state import Message, MessageCategory
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.services.gateway import (
    Gateway,
    install_gateway,
    register_gateway_routes,
)
from penguin.web.services.gateway_activity import Activity
from penguin.web.services.gateway_rpc import _handle

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_RPC = "ws://127.0.0.1/api/v1/gateway/rpc"
_HOOK = "/api/v1/gateway/webhook"
_OPERATOR = {"X-API-Key": "operator-test-key"}
_RELAY = {"X-Penguin-Webhook-Key": "dedicated-test-key"}


@pytest.fixture
def app(core: Any, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        async with application.state.gateway.lifespan():
            yield

    monkeypatch.setenv("PENGUIN_WEBHOOK_KEY", "dedicated-test-key")
    monkeypatch.setenv("PENGUIN_PUBLIC_ENDPOINTS", "/api/v1/,/mcp/")
    monkeypatch.setenv("LINK_API_KEY", "link-test-key")
    application = FastAPI(lifespan=lifespan)
    auth = AuthConfig(daemon=True)
    application.state.auth_config = auth
    application.add_middleware(AuthenticationMiddleware, config=auth)
    register_gateway_routes(application)
    install_gateway(application, core)
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url="http://127.0.0.1") as connection:
        yield connection


def rpc(socket: Any, method: str, **params: Any) -> dict[str, Any]:
    socket.send_json({"jsonrpc": "2.0", "id": 123, "method": method, "params": params})
    response = socket.receive_json()
    assert response["id"] == 123 and response["jsonrpc"] == "2.0"
    return response


def test_mandatory_auth_and_distinct_keys(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_WEBHOOK_KEY", "operator-test-key")
    with pytest.raises(ValueError, match="dedicated credential"):
        AuthConfig(daemon=True)
    assert not AuthConfig().webhook_key
    monkeypatch.delenv("PENGUIN_WEBHOOK_KEY")
    application = FastAPI()
    application.state.auth_config = AuthConfig(daemon=True)
    application.state.auth_config.auth_enabled = False
    with pytest.raises(RuntimeError, match="requires authentication"):
        register_gateway_routes(application)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        _RELAY,
        {"X-API-Key": "link-test-key"},
        {"X-API-Key": "bogus"},
        {**_OPERATOR, "Origin": "http://other.test"},
    ],
)
def test_restricted_connections_refused(
    client: TestClient, headers: dict[str, str]
) -> None:
    with pytest.raises(WebSocketDisconnect) as reason:
        with client.websocket_connect(_RPC, headers=headers):
            pytest.fail("handshake accepted")
    assert reason.value.code == 1008


def test_webhook_auth_limits_and_isolation(client: TestClient, core: Any) -> None:
    payload = {"event": {"text": "hello"}, "session_id": "relay"}
    assert client.post(_HOOK, json=payload).status_code == 401
    assert (
        client.post(
            _HOOK, headers={**_RELAY, "host": "another.test"}, json=payload
        ).status_code
        == 400
    )
    assert client.post(_HOOK, headers=_RELAY, content="x").status_code == 415
    assert (
        client.post(_HOOK, headers=_RELAY, json={"text": "a" * 270000}).status_code
        == 413
    )
    for data in ([], {"event": "bad"}, {"text": ""}, {"text": "h", "agent_id": "x"}):
        assert client.post(_HOOK, headers=_RELAY, json=data).status_code == 422
    core.process.assert_not_awaited()
    result = client.post(_HOOK, headers=_RELAY, json=payload)
    assert result.status_code == 200 and result.json()["text"] == "Reply to hello"
    assert result.json()["session_id"].startswith("gw_webhook_")
    assert client.post(_HOOK, headers=_OPERATOR, json=payload).json() == result.json()
    with client.websocket_connect(_RPC, headers=_OPERATOR) as ws:
        err = rpc(
            ws, "chat", text="cross-channel", session_id=result.json()["session_id"]
        )
        assert err["error"]["data"] == "INVALID_SESSION"
    core.tool_manager.permission_enforcer = None
    assert client.post(_HOOK, headers=_RELAY, json=payload).status_code == 503
    assert core.process.await_count == 2


def test_gateway_respects_project_subdirectory_for_execution(
    core: Any, project: Path
) -> None:
    """A Git-root configuration must never widen the execution context."""
    root = project / "subdir"
    root.mkdir()
    core.conversation_manager.bootstrap = WorkspaceBootstrap(root)
    application = FastAPI()
    application.state.auth_config = AuthConfig(daemon=True)
    register_gateway_routes(application)
    gateway = install_gateway(application, core)

    async def check_root(**kwargs: Any) -> dict[str, str]:
        context = get_current_execution_context()
        assert context and context.project_root == str(root)
        assert context.directory == str(root)
        return {"assistant_response": "ok"}

    core.process.side_effect = check_root
    assert gateway.config.path == project / ".penguin" / "config.yml"
    assert gateway.dispatcher.project == root
    with TestClient(application) as connection:
        with connection.websocket_connect(_RPC, headers=_OPERATOR) as socket:
            assert rpc(socket, "chat", text="report")["result"]["text"] == "ok"
            assert rpc(socket, "status")["result"]["project"] == str(root)


def test_rpc_validation_keeps_connection_usable(client: TestClient, core: Any) -> None:
    with client.websocket_connect(
        _RPC, headers={**_OPERATOR, "origin": "http://127.0.0.1"}
    ) as socket:
        for raw, code in [("{}", -32600), ("[", -32700), (" " * 270000, -32600)]:
            socket.send_text(raw)
            assert socket.receive_json()["error"]["code"] == code
        assert rpc(socket, "random")["error"]["code"] == -32601
        assert rpc(socket, "chat", text=" ")["error"]["code"] == -32602
        assert (
            rpc(socket, "chat", text="secret", agent_id="../path")["error"]["code"]
            == -32602
        )
        success = rpc(socket, "chat", text="hello")["result"]
        assert success["text"] == "Reply to hello"
        assert success["session_id"].startswith("gw_cli_")
        core.process.side_effect = RuntimeError("sensitive-provider-detail")
        failure = rpc(socket, "chat", text="private")
        assert failure["error"]["code"] == -32603
        assert "sensitive" not in json.dumps(failure)
        assert rpc(socket, "status")["result"]["events"][-1]["event"] == "gateway.error"
        socket.send_bytes(b"binary")
        assert socket.receive()["code"] == 1003


def test_cancel_is_limited_to_a_scheduled_run_in_this_project(
    app: FastAPI, client: TestClient, project: Path
) -> None:
    scheduler = app.state.gateway.scheduler
    scheduler.paused = True
    current = scheduler.store
    other = JobStore(current.storage, project.parent)
    job = ScheduledJob(id="ping", prompt="sensitive", interval_seconds=30)
    for instance in (current, other):
        instance.add(job, 0)
    (claim,) = current.claim(30, 1)
    (foreign,) = other.claim(30, 1)
    with client.websocket_connect(_RPC, headers=_OPERATOR) as socket:
        assert rpc(socket, "jobs.cancel", run_id="../")["error"]["code"] == -32602
        blocked = rpc(socket, "jobs.cancel", run_id=foreign.run_id)
        assert blocked["error"]["data"] == "UNKNOWN_RUN"
        assert other.history("ping")[0]["status"] == "running"
        first = rpc(socket, "jobs.cancel", run_id=claim.run_id)["result"]
        assert first["status"] == "cancelling"
        assert rpc(socket, "jobs.cancel", run_id=claim.run_id)["result"] == first
        assert (
            rpc(socket, "jobs.runs", id="ping")["result"][0]["status"] == "cancelling"
        )
        assert rpc(socket, "jobs.list")["result"][0]["next_run"] == 60
    current.recover(31)
    assert current.history("ping")[0]["status"] == "cancelled"


def test_rpc_schedule_and_config(client: TestClient, project: Path) -> None:
    with client.websocket_connect(_RPC, headers=_OPERATOR) as socket:
        assert rpc(socket, "jobs.list")["result"] == []
        spec = dict(id="daily", prompt="monitor", interval_seconds=3600)
        invalid = rpc(
            socket, "jobs.add", **spec, delivery={"channel": "channel", "target": "mcp"}
        )
        assert invalid["error"]["data"] == "UNKNOWN_CHANNEL"
        assert rpc(socket, "jobs.add", **spec)["result"] == {"id": "daily"}
        assert rpc(socket, "jobs.add", **spec)["error"]["data"] == "DUPLICATE_JOB"
        assert rpc(socket, "jobs.runs", id="daily")["result"] == []
        assert rpc(socket, "jobs.list")["result"][0]["next_run"] > 0
        assert rpc(socket, "jobs.remove", id="daily")["result"]["id"] == "daily"
        assert rpc(socket, "jobs.list")["result"] == []
        before = rpc(socket, "config.read")["result"]
        invalid = rpc(socket, "config.save", revision=before["revision"], text="[")
        assert invalid["error"]["data"] == "INVALID_CONFIG"
        text = "gateway:\n  concurrency: 3\n"
        after = rpc(socket, "config.save", revision=before["revision"], text=text)[
            "result"
        ]
        assert (project / ".penguin" / "config.yml").read_text() == text
        assert before["revision"] != after["revision"]
        assert rpc(socket, "config.save", **before)["error"]["data"] == "STALE_CONFIG"


def test_dashboard_projections_and_transcript(
    client: TestClient, core: Any, app: FastAPI
) -> None:
    manager = core.conversation_manager.session_manager
    session = manager.create_session()
    for role, value in [
        ("system", "secret"),
        ("user", [{"type": "text", "text": "question"}]),
        ("tool", "secret"),
        ("assistant", "answer"),
    ]:
        session.add_message(
            Message(role=role, content=value, category=MessageCategory.DIALOG)
        )
    manager.save_session(session)
    current = manager.create_session()
    app.state.gateway.dispatcher.active["another"] = "qa"
    core.project_manager.list_projects.return_value = [
        SimpleNamespace(id="pr", name="Garden")
    ]
    core.project_manager.list_tasks.return_value = [
        SimpleNamespace(
            id="t", title="Test", project_id="pr", status="active", priority=2
        )
    ]
    with client.websocket_connect(_RPC, headers=_OPERATOR) as socket:
        snapshot = rpc(socket, "status")["result"]
        assert snapshot["tasks"][0]["title"] == "Test"
        assert snapshot["tasks"][0]["project_name"] == "Garden"
        assert snapshot["model_ready"] and not snapshot["mcp_requested"]
        assert {a["id"]: a["state"] for a in snapshot["agents"]} == {
            "default": "idle",
            "qa": "running",
        }
        assert snapshot["sessions"][0]["active"]
        assert snapshot["channels"] == ["cli", "webhook"]
        assert (
            rpc(socket, "sessions.get", id="lost")["error"]["data"] == "UNKNOWN_SESSION"
        )
        messages = rpc(socket, "sessions.get", id=session.id)["result"]
        assert [m["text"] for m in messages] == ["question", "answer"]
        assert manager.current_session is current


def test_live_notifications_and_cleanup(app: FastAPI, core: Any) -> None:
    gateway: Gateway = app.state.gateway
    with TestClient(app) as client:
        with client.websocket_connect(_RPC, headers=_OPERATOR) as events:
            assert rpc(events, "events.subscribe")["result"]["subscribed"]
            with client.websocket_connect(_RPC, headers=_OPERATOR) as caller:
                result = rpc(caller, "chat", text="private prompt")["result"]
            frames = [events.receive_json(), events.receive_json()]
            assert [item["params"]["event"] for item in frames] == [
                "gateway.request",
                "gateway.response",
            ]
            assert "private prompt" not in json.dumps(frames)
            assert all(
                item["params"]["session_id"] == result["session_id"] for item in frames
            )
    assert not gateway.activity._clients
    assert not any(core.event_bus.subscribers.values())
    assert gateway.dispatcher.channels["webhook"].client is None


def test_repeated_subscription_shutdown_reclaims_both_streams(app: FastAPI) -> None:
    gateway = app.state.gateway
    with TestClient(app) as client:
        for _ in range(10):
            for method in ("events.subscribe", "deliveries.subscribe"):
                with client.websocket_connect(_RPC, headers=_OPERATOR) as socket:
                    assert rpc(socket, method)["result"]["subscribed"]
        with client.websocket_connect(_RPC, headers=_OPERATOR) as socket:
            assert rpc(socket, "events.subscribe")["result"]["subscribed"]
            socket.send_text("not a dedicated stream")
            assert socket.receive()["code"] == 1008
    assert not gateway.activity._clients
    assert not gateway.dispatcher.cli._listeners


def test_result_subscription_is_separate_from_activity(app: FastAPI) -> None:
    dispatcher = app.state.gateway.dispatcher
    job = ScheduledResult(
        session_id="source",
        agent_id="qa",
        text="private",
        job_id="review",
        run_id="a" * 32,
    )
    destination = DeliveryConfig(channel="channel", target="cli")
    with (
        TestClient(app) as client,
        client.websocket_connect(_RPC, headers=_OPERATOR) as events,
        client.websocket_connect(_RPC, headers=_OPERATOR) as listener,
    ):
        assert rpc(events, "events.subscribe")["result"]["subscribed"]
        assert rpc(listener, "deliveries.subscribe")["result"]["subscribed"]
        assert client.portal
        client.portal.call(dispatcher.deliver, job, destination)
        delivered = listener.receive_json()
        assert delivered["method"] == "delivery"
        assert delivered["params"] == job.model_dump() | {"target": "cli"}
        activity = events.receive_json()
        assert activity["params"]["event"] == "gateway.delivery"
        assert activity["params"]["channel"] == "cli"
        assert activity["params"]["run_id"] == job.run_id
        assert "private" not in json.dumps(activity)
    assert not dispatcher.cli._listeners


async def test_slow_subscriber_and_content_filter(core: Any) -> None:
    activity = Activity(core)
    activity.start()
    try:
        with activity.subscribe() as stream:
            for i in range(105):
                await activity.record(
                    "tool_call",
                    {"name": "read", "arguments": "private", "session_id": str(i)},
                )
            await core.event_bus.emit(
                "token_update", {"usage": {"total_tokens": 18}, "content": "private"}
            )
            await core.event_bus.emit("error", {"error": "private"})
            assert stream.qsize() == len(activity.recent) == 100
            assert (
                activity.recent[0]["tool"] == "read" and activity.recent[0]["id"] == 8
            )
            assert activity.recent[-2]["total_tokens"] == 18
            await core.event_bus.emit("token_update", {"current_total_tokens": 589})
            assert activity.recent[-1]["current_tokens"] == 589
            assert "private" not in json.dumps(list(activity.recent))
    finally:
        activity.stop()


async def test_failed_rpc_cancellation_releases_gate(app: FastAPI, core: Any) -> None:
    started = asyncio.Event()

    async def blocked(**kw: Any) -> None:
        started.set()
        await asyncio.Future()

    core.process.side_effect = blocked
    raw = json.dumps(
        {"id": 1, "jsonrpc": "2.0", "method": "chat", "params": {"text": "test"}}
    )
    gateway = app.state.gateway
    operation = asyncio.create_task(_handle(gateway, raw))
    await asyncio.wait_for(started.wait(), 2)
    gateway.watcher.ready = Mock(return_value=True)
    assert not gateway.can_reload()
    assert gateway.scheduler.paused
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert gateway.can_reload()
    gateway.watcher.ready.return_value = False
    assert not gateway.can_reload() and not gateway.scheduler.paused


def test_missing_optional_mcp_does_not_break_startup(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.integrations.mcp import server

    monkeypatch.setattr(server, "HAS_MCP_SERVER_SDK", False)
    gateway = app.state.gateway
    gateway.mount_mcp(app)
    assert gateway.mcp is None and "mcp" not in gateway.dispatcher.channels
