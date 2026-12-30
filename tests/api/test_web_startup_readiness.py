"""Exercise real middleware while construction is blocked in a worker thread."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from penguin.cli import opencode_launcher
from penguin.web import app as web_app, routes, sse_events
from penguin.web.integrations import github_webhook
from penguin.web.services import chat_requests


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "test-startup-key")
    for name in (
        "PENGUIN_A2A_API_KEY",
        "LINK_INFERENCE_BASE_URL",
        "LINK_INFERENCE_URL",
        "LINK_PREWARM_ORIGIN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(web_app, "_ensure_env_loaded", lambda: None)
    monkeypatch.setattr(web_app, "_rehydrate_provider_credentials", Mock())
    monkeypatch.setattr(web_app, "config", {})
    monkeypatch.setattr(web_app, "start_vcs_watcher", Mock())
    monkeypatch.setattr(web_app, "stop_vcs_watcher", AsyncMock())
    monkeypatch.setattr(web_app, "get_file_search_service", lambda: AsyncMock())
    monkeypatch.setattr(
        web_app,
        "ConnectionPoolManager",
        Mock(get_instance=Mock(return_value=SimpleNamespace(close_all=AsyncMock()))),
    )
    monkeypatch.setattr(routes.router, "core", None, raising=False)
    monkeypatch.setattr(github_webhook.router, "core", None, raising=False)
    monkeypatch.setattr(routes, "_setup_approval_websocket_callbacks", Mock())
    monkeypatch.setattr(routes, "_setup_question_event_callbacks", Mock())
    monkeypatch.setattr(sse_events, "set_core_instance", Mock())
    monkeypatch.setattr(sse_events, "flush_runtime_event_ledger", AsyncMock())
    monkeypatch.setattr(chat_requests, "stop_chat_requests", AsyncMock())
    closed = Mock()
    monkeypatch.setattr(
        "penguin.core_runtime.session_lookup.close_session_stores", closed
    )
    core = SimpleNamespace(
        config=SimpleNamespace(),
        tool_manager=SimpleNamespace(
            shutdown_background_agents=AsyncMock(), stop_memory_indexing=AsyncMock()
        ),
    )
    entered, release = threading.Event(), threading.Event()

    def build() -> SimpleNamespace:
        entered.set()
        assert release.wait(10)
        return core

    factory = Mock(side_effect=build)
    monkeypatch.setattr(web_app, "get_or_create_core", factory)
    return SimpleNamespace(
        core=core,
        entered=entered,
        release=release,
        closed=closed,
        factory=factory,
    )


@pytest.mark.asyncio
async def test_liveness_precedes_readiness_and_preserves_auth(
    runtime: SimpleNamespace,
) -> None:
    app = web_app.create_app()
    runtime.factory.assert_not_called()
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport, base_url="http://penguin.test"
        ) as client,
    ):
        try:
            assert await asyncio.to_thread(runtime.entered.wait, 3)
            response = await client.get("/api/v1/health")
            assert response.status_code == 200
            assert response.json()["status"] == "starting"
            assert response.json()["service"] == "penguin"
            assert response.json()["ready"] is False
            assert "agent_capacity" not in response.json()
            assert (await client.get("/api/v1/capabilities")).status_code == 401
            busy = await client.get(
                "/api/v1/capabilities", headers={"X-API-Key": "test-startup-key"}
            )
            assert busy.status_code == 503
            assert busy.headers["retry-after"] == "1"
            assert busy.json()["detail"]["error"]["code"] == "RUNTIME_STARTING"
            send = AsyncMock()
            await app(
                {
                    "type": "websocket",
                    "path": "/ws",
                    "headers": [],
                    "scheme": "ws",
                    "query_string": b"",
                    "root_path": "",
                },
                AsyncMock(),
                send,
            )
            send.assert_awaited_once_with({"type": "websocket.close", "code": 1013})
        finally:
            runtime.release.set()
        await asyncio.wait_for(app.state.startup.task, 3)
        ready = await client.get("/api/v1/health")
        assert ready.status_code == 200
        assert ready.json()["ready"] is True
        assert "agent_capacity" in ready.json()
        assert routes.router.core is runtime.core
        runtime.factory.assert_called_once()
    runtime.closed.assert_called_once_with(runtime.core)
    runtime.core.tool_manager.stop_memory_indexing.assert_awaited_once()
    assert app.state.startup.phase == "stopped"


@pytest.mark.asyncio
async def test_failure_is_terminal_and_does_not_disclose_configuration(
    runtime: SimpleNamespace,
) -> None:
    runtime.factory.side_effect = ValueError("private startup value")
    app = web_app.create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://penguin.test"
        ) as client,
    ):
        await asyncio.wait_for(app.state.startup.task, 3)
        for _ in range(2):
            failed = await client.get("/api/v1/health")
            assert failed.status_code == 503
            assert failed.json()["status"] == "failed"
            assert not failed.json()["ready"]
            assert "private" not in failed.text
            assert "retry-after" not in failed.headers
        runtime.factory.assert_called_once()
        assert routes.router.core is None


@pytest.mark.asyncio
async def test_shutdown_joins_a_still_starting_core(runtime: SimpleNamespace) -> None:
    app = web_app.create_app()
    async with app.router.lifespan_context(app):
        assert await asyncio.to_thread(runtime.entered.wait, 3)
        asyncio.get_running_loop().call_soon(runtime.release.set)
    runtime.closed.assert_called_once_with(runtime.core)


def test_launcher_reuses_starting_process(monkeypatch: pytest.MonkeyPatch) -> None:
    phases = Mock(side_effect=["starting", "ready"])
    monkeypatch.setattr(opencode_launcher, "_server_phase", phases)
    monkeypatch.setattr(opencode_launcher.time, "sleep", lambda _: None)
    assert opencode_launcher._is_server_running("http://local", startup_timeout=5)
    assert phases.call_count == 2


@pytest.mark.parametrize("state", ["starting", "failed"])
def test_launcher_never_replaces_a_booting_or_failed_server(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(opencode_launcher, "_server_phase", Mock(return_value=state))
    with pytest.raises(RuntimeError, match="did not finish starting"):
        opencode_launcher._is_server_running("http://local", startup_timeout=0)
