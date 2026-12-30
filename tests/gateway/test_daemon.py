"""Detached control state, CLI commands, service definitions and local RPC."""

from __future__ import annotations

import json
import os
import plistlib
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from filelock import FileLock
from typer.testing import CliRunner
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from penguin.cli import daemon as cli, entrypoint
from penguin.daemon import client, control, supervisor
from penguin.daemon.control import DaemonError, Instance
from penguin.daemon.units import render_unit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
def record(project: Path) -> Instance:
    control.directory().mkdir()
    return Instance(
        pid=os.getpid(),
        port=8080,
        project=str(project),
        instance="a" * 32,
        state="running",
    )


def test_polling_before_publication_does_not_contend_for_supervisor_lock(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = Mock()
    monkeypatch.setattr(control, "FileLock", probe)
    assert control.current() is None
    probe.assert_not_called()


def test_control_follows_lock_owner_only(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = control.directory()
    (root / "daemon.pid").write_text(str(record.pid))
    record.publish()
    assert control.current() is None
    assert not control.stop()
    assert not record.stop_file.exists()
    with FileLock(root / "daemon.lock"):
        assert control.current() == record
        with pytest.raises(DaemonError, match="already running"):
            control.start(8080)
        with pytest.raises(DaemonError, match="Another Penguin"):
            supervisor.serve(0)
        assert control.current() == record
        with pytest.raises(DaemonError, match="draining"):
            control.stop(timeout=0)
        assert record.stop_file.exists()
        replacement = record.model_copy(update={"instance": "b" * 32})
        assert not replacement.stop_file.exists()

        def replace(_seconds: float) -> None:
            replacement.publish()

        monkeypatch.setattr(control.time, "sleep", replace)
        assert control.stop()
        assert control.current() == replacement and not replacement.stop_file.exists()
        (root / "daemon.json").write_text("corrupt")
        assert control.current() is None


def test_supervisor_binds_only_loopback_and_releases_lock_after_failure(
    record: Instance,
) -> None:
    root = control.directory()
    with supervisor._bind(0) as sock:
        host, port = sock.getsockname()
        assert host == "127.0.0.1"
        with pytest.raises(OSError):
            supervisor.serve(port)
    assert not (root / "daemon.json").exists()
    assert not (root / "daemon.pid").exists()
    with FileLock(root / "daemon.lock", timeout=0):
        assert not control.current()


def test_start_failure_and_timeout_are_owned_by_launch_nonce(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = Mock()
    launch = Mock(return_value=child)
    monkeypatch.setattr(control.subprocess, "Popen", launch)
    child.poll.return_value = None
    with pytest.raises(DaemonError, match="Timed out"):
        control.start(8080, timeout=0)
    argv = launch.call_args.args[0]
    assert argv[0] == sys.executable and argv[-3:-1] == ["penguin.daemon", "8080"]
    assert (control.directory() / f"stop-{argv[-1]}").exists()
    assert "operator-test-key" not in repr(argv)
    child.poll.return_value = 1
    with pytest.raises(DaemonError, match="exited"):
        control.start(8080)


def test_start_waits_for_its_worker_not_an_older_record(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = Mock()
    child.poll.return_value = None
    launch = Mock(return_value=child)
    monkeypatch.setattr(control.subprocess, "Popen", launch)
    monkeypatch.setattr(control, "uuid4", lambda: Mock(hex=record.instance))
    states = [
        None,
        record.model_copy(update={"instance": "c" * 32}),
        record.model_copy(update={"state": "starting"}),
        record,
    ]
    monkeypatch.setattr(control, "current", Mock(side_effect=states))
    delay = Mock()
    monkeypatch.setattr(control.time, "sleep", delay)
    assert control.start(8080) == record
    launch.assert_called_once()
    assert delay.call_count == 2


def test_log_tail_and_follow(record: Instance, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not list(control.logs(10))
    path = control.directory() / "daemon.log"
    path.write_text("one\ntwo\nthree\n")
    assert list(control.logs(2)) == ["two\n", "three\n"]
    follow = control.logs(0, follow=True)

    def append(seconds: float) -> None:
        with path.open("a") as stream:
            stream.write("four\n")

    monkeypatch.setattr(control.time, "sleep", append)
    with FileLock(control.directory() / "daemon.lock"):
        record.publish()
        assert next(follow) == "four\n"
    assert list(follow) == []


def test_credential_selection_requires_ready_owner(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "current", lambda: record)
    cache = Mock(return_value="local-token")
    monkeypatch.setattr(client, "read_local_auth_token", cache)
    record.state = "reloading"
    with pytest.raises(DaemonError, match="not ready"):
        client.connect_info()
    record.state = "running"
    assert client.connect_info() == (record, "operator-test-key")
    monkeypatch.setenv("PENGUIN_API_KEY", "explicit")
    assert client.connect_info() == (record, "explicit")
    cache.assert_not_called()
    monkeypatch.delenv("PENGUIN_API_KEY")
    monkeypatch.delenv("PENGUIN_API_KEYS")
    assert client.connect_info() == (record, "local-token")
    cache.return_value = None
    with pytest.raises(DaemonError, match="PENGUIN_API_KEY"):
        client.connect_info()


async def test_rpc_correlates_replies_and_does_not_replay_commands(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "current", lambda: record)
    socket = AsyncMock()
    options = []

    @asynccontextmanager
    async def connect(
        uri: str, *, additional_headers: dict[str, str], proxy: Any = True, **kw: Any
    ):
        assert uri == "ws://127.0.0.1:8080/api/v1/gateway/rpc"
        assert proxy is None
        assert additional_headers == {"X-API-Key": "operator-test-key"}
        options.append(kw)
        yield socket

    def respond() -> str:
        body = json.loads(socket.send.await_args.args[0])
        return json.dumps({"id": body["id"], "result": body["method"]})

    monkeypatch.setattr(client.websockets, "connect", connect)
    socket.recv.side_effect = respond
    assert await client.rpc("status") == "status"
    socket.recv.side_effect = OSError("connection dropped")
    with pytest.raises(DaemonError, match="connection failed"):
        await client.rpc("jobs.add", {"id": "only-once"})
    socket.recv.side_effect = None
    socket.recv.return_value = '{"id":"wrong","result":1}'
    with pytest.raises(DaemonError, match="Mismatched"):
        await client.rpc("status")
    assert len(options) == socket.send.await_count == 3


async def test_rpc_stream_and_error_frames(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "current", lambda: record)
    socket = AsyncMock()

    @asynccontextmanager
    async def connect(uri: str, *, extra_headers: dict[str, str], **kw: Any):
        assert extra_headers["X-API-Key"] == "operator-test-key"
        assert "proxy" not in kw
        yield socket

    response = {"result": {"subscribed": True}}

    def respond() -> str:
        request = json.loads(socket.send.await_args.args[0])
        assert request["method"] == "deliveries.subscribe"
        return json.dumps({"id": request["id"], **response})

    monkeypatch.setattr(client.websockets, "connect", connect)
    socket.recv.side_effect = respond
    item = {"job_id": "pulse", "text": "all done"}
    socket.__aiter__.return_value = [json.dumps({"method": "delivery", "params": item})]
    assert [frame async for frame in client.deliveries()] == [item]
    socket.__aiter__.return_value = ['{"method":"event"}']
    with pytest.raises(DaemonError, match="Invalid gateway delivery"):
        await anext(client.deliveries())
    for response, reason in [
        ({}, "Missing"),
        ({"error": {"message": "offline"}}, "offline"),
        ({"error": {}}, "Invalid"),
        ({"result": {}}, "refused"),
    ]:
        with pytest.raises(DaemonError, match=reason):
            await anext(client.deliveries())


async def test_subscription_reconnects_on_reload_and_exits_on_stop(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planned restart can retry a read-only subscription, never a chat."""
    connections = []
    updated = record.model_copy(update={"generation": record.generation + 1})
    states = [
        record.model_copy(update={"state": "reloading"}),
        updated,
        updated.model_copy(update={"state": "stopping"}),
    ]
    monkeypatch.setattr(client, "current", Mock(side_effect=states))
    delay = AsyncMock()
    monkeypatch.setattr(client.asyncio, "sleep", delay)

    async def messages(text: str) -> AsyncIterator[str]:
        yield json.dumps({"method": "delivery", "params": {"text": text}})
        raise ConnectionClosedError(Close(1012, "service restart"), None)

    @asynccontextmanager
    async def subscribe(method: str, *, owner: str | None):
        assert method == "deliveries.subscribe"
        connections.append(owner)
        info = updated if owner else record
        yield info, messages(str(info.generation)), {"subscribed": True}

    monkeypatch.setattr(client, "_exchange", subscribe)
    results = [item["text"] async for item in client.deliveries()]
    assert results == ["0", "1"]
    assert connections == [None, record.instance]
    delay.assert_awaited_once()


async def test_listener_does_not_follow_an_unrelated_owner(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = record.model_copy(update={"instance": "b" * 32})
    monkeypatch.setattr(client, "current", lambda: new)
    assert not await client._wait_for_reload(record)
    with pytest.raises(DaemonError, match="instance changed"):
        async with client._exchange("deliveries.subscribe", owner=record.instance):
            pytest.fail("Credentials sent to a different supervisor")


def test_cli_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()

    async def messages() -> AsyncIterator[dict[str, str]]:
        yield {"job_id": "pulse", "text": "done"}

    monkeypatch.setattr(cli, "deliveries", messages)
    assert runner.invoke(cli.daemon_app, ["listen"]).stdout.strip() == "[pulse] done"
    data = runner.invoke(cli.daemon_app, ["listen", "--json"])
    assert json.loads(data.stdout) == {"job_id": "pulse", "text": "done"}
    monkeypatch.setattr(cli, "deliveries", Mock(side_effect=DaemonError("offline")))
    assert runner.invoke(cli.daemon_app, ["listen"]).exit_code == 1
    monkeypatch.setattr(cli, "deliveries", Mock(side_effect=KeyboardInterrupt()))
    assert runner.invoke(cli.daemon_app, ["listen"]).exit_code == 0


def test_units_preserve_the_selected_environment(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Path(record.project) / "project with 20% space"
    monkeypatch.setattr(sys, "executable", "/opt/My $folder/uv-python")
    systemd = render_unit("systemd", 8080, project)
    assert f"WorkingDirectory={str(project.resolve()).replace('%', '%%')}\n" in systemd
    assert 'ExecStart="/opt/My $$folder/uv-python"' in systemd
    assert '"penguin.daemon" "8080"' in systemd
    assert "Restart=on-failure" in systemd and "operator-test-key" not in systemd
    launchd = plistlib.loads(render_unit("launchd", 8080, project).encode())
    assert launchd["RunAtLoad"] and not launchd["KeepAlive"]["SuccessfulExit"]
    assert launchd["WorkingDirectory"] == str(project.resolve())
    assert launchd["ProgramArguments"] == [
        sys.executable,
        "-P",
        "-m",
        "penguin.daemon",
        "8080",
    ]
    monkeypatch.setattr(sys, "executable", "bad\npath")
    with pytest.raises(ValueError, match="control characters"):
        render_unit("systemd", 8080, project)


def test_cli_first_run_awaits_setup_and_honors_explicit_skip(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.cli import cli as full

    runner = CliRunner()
    ask = AsyncMock(return_value={"error": "setup interrupted"})
    init = AsyncMock()
    direct = AsyncMock()
    monkeypatch.setattr(full, "setup_available", True)
    monkeypatch.setattr(full, "check_first_run", lambda: True)
    monkeypatch.setattr(full, "run_setup_wizard", ask)
    monkeypatch.setattr(full, "_initialize_core_components_globally", init)
    monkeypatch.setattr(full, "_run_penguin_direct_prompt", direct)
    monkeypatch.setattr(
        full, "_preconfigure_cli_environment", Mock(return_value=(None, project))
    )
    monkeypatch.delenv("PENGUIN_NO_SETUP")
    args = ["-p", "review", "--output-format", "json"]
    result = runner.invoke(full.app, args)
    assert result.exit_code == 1 and "setup interrupted" in result.output
    ask.assert_awaited_once()
    init.assert_not_awaited()
    monkeypatch.setenv("PENGUIN_NO_SETUP", "1")
    result = runner.invoke(full.app, args)
    assert result.exit_code == 0, result.output
    ask.assert_awaited_once()
    init.assert_awaited_once()
    direct.assert_awaited_once_with("review", "json")


def test_cli_lifecycle_and_lightweight_dispatch(
    record: Instance,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = CliRunner()
    monkeypatch.setattr(control, "start", lambda port: record)
    assert (
        record.url in runner.invoke(cli.daemon_app, ["start", "--port", "8080"]).stdout
    )
    assert runner.invoke(cli.daemon_app, ["start", "--port", "65536"]).exit_code != 0
    assert json.loads(runner.invoke(cli.daemon_app, ["status", "--json"]).stdout) == {
        "state": "stopped"
    }
    assert "already stopped" in runner.invoke(cli.daemon_app, ["stop"]).stdout
    monkeypatch.setattr(control, "current", lambda: record)
    assert entrypoint.main(["daemon", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["port"] == 8080
    assert entrypoint._routes_to_cli(["schedule", "list"])
    assert entrypoint._routes_to_cli(["--daemon", "-p", "hello"])
    assert not entrypoint._routes_to_cli([])


def test_cli_diagnostics_and_browser_authorization(
    record: Instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    assert "stopped" in runner.invoke(cli.daemon_app, ["status"]).stdout
    monkeypatch.setattr(control, "current", lambda: record)
    assert record.url in runner.invoke(cli.daemon_app, ["status"]).stdout
    assert "ExecStart=" in runner.invoke(cli.daemon_app, ["unit", "systemd"]).stdout
    (control.directory() / "daemon.log").write_text("first\nlast\n")
    assert runner.invoke(cli.daemon_app, ["logs", "-n", "1"]).stdout == "last\n"
    browser = Mock(return_value=True)
    monkeypatch.setattr(cli.webbrowser, "open", browser)
    monkeypatch.setattr(cli, "connect_info", lambda: (record, "local+token"))
    result = runner.invoke(cli.daemon_app, ["dashboard"])
    browser.assert_called_once_with(f"{record.url}/dashboard#local_token=local%2Btoken")
    assert result.exit_code == 0 and not result.output
    browser.return_value = False
    result = runner.invoke(cli.daemon_app, ["dashboard"])
    assert result.exit_code == 1 and "token" not in result.output
    for owner, method, command in (
        (cli, "connect_info", "dashboard"),
        (control, "start", "start"),
        (control, "stop", "stop"),
    ):
        monkeypatch.setattr(owner, method, Mock(side_effect=DaemonError("unavailable")))
        result = runner.invoke(cli.daemon_app, [command])
        assert result.exit_code == 1 and "unavailable" in result.stderr


def test_cli_chat_and_schedule_payloads(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    call = AsyncMock(return_value={"session_id": "reply", "text": "done"})
    monkeypatch.setattr(cli, "rpc", call)
    result = runner.invoke(
        cli.daemon_app, ["chat", "-", "--agent", "qa", "--json"], input="prompt"
    )
    assert json.loads(result.stdout)["text"] == "done"
    call.assert_awaited_once_with(
        "chat", {"agent_id": "qa", "text": "prompt", "session_id": None}
    )
    result = runner.invoke(cli.daemon_app, ["chat"], input="first\nsecond\n/exit\n")
    assert result.exit_code == 0 and "Resume" in result.stderr
    assert call.await_args.args[1] == {
        "agent_id": "default",
        "text": "second",
        "session_id": "reply",
    }
    call.return_value = {"id": "pulse"}
    args = [
        "add",
        "pulse",
        "check",
        "--every",
        "60",
        "--offset",
        "7",
        "--session",
        "dest",
    ]
    result = runner.invoke(cli.schedule_app, args)
    assert result.exit_code == 0 and "Scheduled pulse" in result.stdout
    payload = call.await_args.args[1]
    assert payload["interval_seconds"] == 60 and payload["offset_seconds"] == 7
    assert payload["delivery"] == {"channel": "session", "target": "dest"}
    assert runner.invoke(cli.schedule_app, [*args, "--webhook", "ops"]).exit_code != 0
    result = runner.invoke(cli.schedule_app, [*args[:-2], "--channel", "cli"])
    assert result.exit_code == 0
    assert call.await_args.args[1]["delivery"] == {
        "channel": "channel",
        "target": "cli",
    }
    assert runner.invoke(cli.schedule_app, ["runs", "pulse"]).exit_code == 0
    call.assert_awaited_with("jobs.runs", {"id": "pulse"})
    assert (
        "Removed pulse" in runner.invoke(cli.schedule_app, ["remove", "pulse"]).stdout
    )
    call.assert_awaited_with("jobs.remove", {"id": "pulse"})
    assert runner.invoke(cli.daemon_app, ["chat"], input="").exit_code == 0
    call.side_effect = DaemonError("offline")
    result = runner.invoke(cli.schedule_app, ["list"])
    assert result.exit_code == 1 and "offline" in result.stderr
