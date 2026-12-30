"""Deterministic supervisor, readiness, shutdown and child ownership tests."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import uvicorn

from penguin.daemon import __main__ as entry, control, supervisor

if TYPE_CHECKING:
    from pathlib import Path


def test_foreground_entrypoint(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = Mock()
    monkeypatch.setattr(entry, "serve", launch)
    monkeypatch.setattr(sys, "argv", ["penguin.daemon", "8080"])
    assert entry.main() == 0
    launch.assert_called_once_with(8080, None)
    launch.side_effect = control.DaemonError("startup failed")
    assert entry.main() == 1


def test_supervisor_drains_before_reloading_then_escalates_only_owned_child(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a clean hot reload, a stop request, then a stuck worker."""
    context = Mock()
    context.Event = threading.Event
    monkeypatch.setattr(supervisor.multiprocessing, "get_context", lambda _: context)
    signals: dict[int, Any] = {}
    monkeypatch.setattr(signal, "signal", signals.__setitem__)
    snapshots = []
    children = []
    real_publish = control.Instance.publish

    def capture(info: control.Instance) -> None:
        real_publish(info)
        assert control.current() == info
        snapshots.append((info.state, info.generation))

    monkeypatch.setattr(control.Instance, "publish", capture)

    def spawn(*, target: Any, args: tuple[Any, ...]) -> Mock:
        assert target is supervisor._worker
        socket, ready, stop, reload = args
        assert socket.getsockname()[0] == "127.0.0.1"
        assert os.environ["PENGUIN_AUTH_ENABLED"] == "true"
        if children:
            children[0].close.assert_called_once()
        child = Mock(exitcode=0)
        child.start.side_effect = ready.set
        child.is_alive.return_value = True
        children.append(child)
        polls = 0

        def join(timeout: float | None = None) -> None:
            nonlocal polls
            if timeout != 0.1:
                assert stop.is_set()
                return
            polls += 1
            assert polls <= 2
            if len(children) == 1:
                if reload.is_set():
                    child.is_alive.return_value = False
                else:
                    reload.set()
            else:
                signals[signal.SIGTERM]()

        def kill() -> None:
            child.is_alive.return_value = False

        child.join.side_effect = join
        child.kill.side_effect = kill
        return child

    context.Process.side_effect = spawn
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "false")
    supervisor.serve(0)
    assert snapshots == [
        ("starting", 0),
        ("running", 1),
        ("reloading", 1),
        ("running", 2),
        ("stopping", 2),
    ]
    assert len(children) == 2
    children[0].terminate.assert_not_called()
    children[0].kill.assert_not_called()
    children[1].terminate.assert_called_once()
    children[1].kill.assert_called_once()
    children[1].close.assert_called_once()
    assert not control.current()
    assert not (control.directory() / "daemon.pid").exists()


def test_unexpected_exit_does_not_restart_or_leave_state(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = Mock()
    context.Event = threading.Event
    child = context.Process.return_value
    child.exitcode = 7
    child.is_alive.return_value = False
    monkeypatch.setattr(supervisor.multiprocessing, "get_context", lambda _: context)
    monkeypatch.setattr(signal, "signal", Mock())
    with pytest.raises(control.DaemonError, match="exit 7"):
        supervisor.serve(0)
    context.Process.assert_called_once()
    child.close.assert_called_once()
    assert not control.current()
    assert not (control.directory() / "daemon.json").exists()


@pytest.mark.parametrize("reason", ["reload", "stop", "orphan", "probe", "startup"])
def test_worker_readiness_and_lifetime(
    project: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Never publish readiness if startup failed, the parent died or a probe failed."""
    import penguin.local_auth as auth
    import penguin.web.app as web
    import penguin.web.middleware.auth as middleware

    ready, stop, reload = threading.Event(), threading.Event(), threading.Event()
    if reason == "stop":
        stop.set()
    app = Mock()
    app.state.gateway.can_reload.return_value = reason == "reload"
    monkeypatch.setattr(web, "create_app", Mock(return_value=app))
    cache = Mock()
    monkeypatch.setattr(auth, "write_local_auth_token", cache)
    monkeypatch.setattr(middleware, "get_startup_auth_token", lambda _: "temporary")
    parent = Mock()
    parent.is_alive.return_value = reason != "orphan"
    monkeypatch.setattr(supervisor.multiprocessing, "parent_process", lambda: parent)
    probe = AsyncMock()
    probe.__aenter__.return_value = probe
    probe.get.return_value = httpx.Response(
        503 if reason == "probe" else 200,
        request=httpx.Request("GET", "http://127.0.0.1/api/v1/health"),
    )
    monkeypatch.setattr(httpx, "AsyncClient", Mock(return_value=probe))
    server = Mock(started=reason != "startup", should_exit=False)
    sock = Mock()
    sock.getsockname.return_value = ("127.0.0.1", 8080)

    async def serve(*, sockets: list[Any]) -> None:
        assert sockets == [sock]
        if server.started:
            for _ in range(20):
                if server.should_exit:
                    return
                await asyncio.sleep(0)
            pytest.fail("Worker did not exit")

    server.serve = serve
    monkeypatch.setattr(uvicorn, "Config", Mock())
    monkeypatch.setattr(uvicorn, "Server", Mock(return_value=server))
    if reason == "startup":
        with pytest.raises(SystemExit, match="3"):
            supervisor._worker(sock, ready, stop, reload)
    else:
        supervisor._worker(sock, ready, stop, reload)
    assert ready.is_set() == (reason == "reload")
    assert reload.is_set() == (reason == "reload")
    assert probe.get.await_count == int(reason in {"reload", "probe"})
    cache.assert_called_once_with("temporary", host="127.0.0.1", port=8080)
