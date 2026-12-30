"""Deterministic workspace supervision, readiness and shutdown contracts."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from penguin.core_runtime import goal_continuation
from penguin.daemon import cli, gateway, supervisor
from penguin.daemon.state import Layout, claim, gateway_owner, resolve_workspace
from penguin.web.services.startup import CoreStartup, StartupMiddleware

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


@pytest.fixture
def layout(project: Path) -> Layout:
    """Select an isolated workspace with a separate tool root."""
    return Layout.for_workspace(resolve_workspace(None), project=project)


def test_foreground_entrypoint(layout: Layout, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = Mock(return_value=0)
    monkeypatch.setattr(supervisor, "supervise", launch)
    args = [
        "daemon",
        "run",
        "--workspace",
        str(layout.workspace),
        "--project",
        str(layout.project_root),
        "--port",
        "8080",
    ]
    assert cli.main(args) == 0
    selected, owner = launch.call_args.args
    assert selected == layout and owner.project == str(layout.project_root)
    assert owner.port == 8080
    launch.side_effect = RuntimeError("startup failed")
    assert cli.main(args) == 1
    assert not layout.pid.exists()


def test_supervisor_drains_before_reloading_then_escalates_only_owned_child(
    layout: Layout,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """Simulate a clean reload, a stop request and a worker that won't exit."""
    context = Mock()
    context.Event = threading.Event
    monkeypatch.setattr(supervisor.multiprocessing, "get_context", lambda _: context)
    signals: dict[int, Any] = {}
    monkeypatch.setattr(signal, "signal", signals.__setitem__)
    generations = []
    children = []
    tokens = []

    def spawn(*, target: Any, args: tuple[Any, ...]) -> Mock:
        assert target is supervisor._worker
        selected, owner, listener, stop, reload_requested = args
        assert selected == layout and gateway_owner(layout) == owner
        assert listener.getsockname() == ("127.0.0.1", unused_tcp_port)
        assert os.environ["PENGUIN_AUTH_ENABLED"] == "true"
        assert os.environ["PENGUIN_PROJECT_ROOT"] == str(layout.project_root)
        assert os.environ["PENGUIN_WORKSPACE"] == str(layout.workspace)
        assert os.getcwd() == str(layout.project_root)
        generations.append((owner.instance_id, owner.generation))
        tokens.append(os.environ["PENGUIN_AUTH_STARTUP_TOKEN"])
        if children:
            children[0].close.assert_called_once()
        child = Mock(exitcode=0)
        child.is_alive.return_value = True
        children.append(child)

        def join(timeout: float | None = None) -> None:
            if timeout != 0.1:
                assert stop.is_set()
            elif len(children) == 1:
                reload_requested.set()
                child.is_alive.return_value = False
            else:
                signals[signal.SIGTERM]()

        child.join.side_effect = join
        child.kill.side_effect = lambda: setattr(child.is_alive, "return_value", False)
        return child

    context.Process.side_effect = spawn
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "false")
    monkeypatch.delenv("PENGUIN_AUTH_STARTUP_TOKEN")
    cwd = os.getcwd()
    assert gateway.run(layout, "127.0.0.1", unused_tcp_port) == 0
    assert os.getcwd() == cwd and os.environ["PENGUIN_AUTH_ENABLED"] == "false"
    assert "PENGUIN_AUTH_STARTUP_TOKEN" not in os.environ
    assert tokens[0] and tokens[0] == tokens[1]
    identity = generations[0][0]
    assert generations == [(identity, 1), (identity, 2)]
    assert len(children) == 2
    children[0].terminate.assert_not_called()
    children[0].kill.assert_not_called()
    children[1].terminate.assert_called_once()
    children[1].kill.assert_called_once()
    children[1].close.assert_called_once()
    assert not gateway_owner(layout) and not layout.pid.exists()


def test_unexpected_exit_does_not_restart_or_leave_state(
    layout: Layout,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    context = Mock()
    context.Event = threading.Event
    child = context.Process.return_value
    child.exitcode = 7
    child.is_alive.return_value = False
    monkeypatch.setattr(supervisor.multiprocessing, "get_context", lambda _: context)
    with pytest.raises(RuntimeError, match="exit 7"):
        gateway.run(layout, "127.0.0.1", unused_tcp_port)
    child.start.assert_called_once()
    child.terminate.assert_not_called()
    child.close.assert_called_once()
    assert not gateway_owner(layout) and not layout.pid.exists()


def test_bind_failure_releases_workspace(layout: Layout) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with pytest.raises(OSError):
            gateway.run(layout, "127.0.0.1", listener.getsockname()[1])
        assert not gateway_owner(layout)


async def _until(check: Any) -> None:
    async with asyncio.timeout(4):
        while not check():
            await asyncio.sleep(0.01)


async def test_reload_waits_for_goals_and_blocks_both_sources(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config edit cannot start another goal attempt or interrupt current work."""
    active = asyncio.Event()
    release = asyncio.Event()
    attempts = []

    async def attempt(_: Any, session_id: str) -> None:
        attempts.append(session_id)
        active.set()
        await release.wait()

    monkeypatch.setattr(goal_continuation.GoalSupervisor, "_attempt", attempt)
    monkeypatch.setattr(
        goal_continuation.goal_authorization, "pending_sessions", lambda _: ["goal"]
    )
    monkeypatch.setattr(goal_continuation, "_POLL_SECONDS", 0.01)
    scheduler = SimpleNamespace(paused=True)
    reload_requested = False

    def can_reload() -> bool:
        scheduler.paused = reload_requested
        return reload_requested

    app = FastAPI()
    app.state.startup = SimpleNamespace(phase="starting")
    app.state.core = SimpleNamespace()
    app.state.gateway = SimpleNamespace(scheduler=scheduler, can_reload=can_reload)
    server = SimpleNamespace(should_exit=False)
    with claim(layout, "127.0.0.1", 8080) as owner:
        controller = gateway.GatewayController(layout, owner)
        controller.configure(app, server)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
            assert controller.supervisor is None and scheduler.paused
            app.state.startup.phase = "ready"
            await asyncio.wait_for(active.wait(), timeout=4)
            assert not scheduler.paused
            reload_requested = True
            await _until(lambda: scheduler.paused)
            assert controller.supervisor.paused and not server.should_exit
            release.set()
            await _until(lambda: server.should_exit)
            assert controller.reload_requested and not controller.failed
        assert attempts == ["goal"]
        assert not controller.supervisor.tasks and controller.supervisor_task.done()


@pytest.mark.parametrize("failure", [True, False])
async def test_gateway_startup_gates_requests_and_closes_on_own_task(
    failure: bool,
) -> None:
    """Health stays live during startup. Failure closes acquired resources."""
    started, release = asyncio.Event(), asyncio.Event()
    order = []

    async def initialize() -> None:
        order.append("core")

    @asynccontextmanager
    async def resources() -> AsyncIterator[None]:
        task = asyncio.current_task()
        started.set()
        try:
            await release.wait()
            if failure:
                raise ValueError("private configuration value")
            yield
        finally:
            assert asyncio.current_task() == task
            order.append("closed")

    startup = CoreStartup(initialize, services=resources)
    app = FastAPI()
    app.add_middleware(StartupMiddleware, startup=startup)
    app.add_api_route("/work", lambda: {"ok": True})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as http:
        assert (await http.get("/work")).status_code == 503
        assert not started.is_set()
        startup.start()
        await asyncio.wait_for(started.wait(), timeout=2)
        assert (await http.get("/api/v1/health")).json()["ready"] is False
        assert (await http.get("/work")).status_code == 503
        release.set()
        await _until(lambda: startup.phase != "starting")
        response = await http.get("/work")
        assert response.status_code == (503 if failure else 200)
        assert "private" not in response.text
        await startup.stop()
    assert startup.phase == "stopped" and order == ["core", "closed"]
