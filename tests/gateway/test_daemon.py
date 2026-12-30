"""Detached control state, CLI commands, service definitions and local RPC."""

from __future__ import annotations

import json
import os
import plistlib
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
import typer
from typer.testing import CliRunner
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from penguin.cli import daemon as cli, entrypoint
from penguin.daemon import client, control
from penguin.daemon.client import DaemonError
from penguin.daemon.services import render_units
from penguin.daemon.state import Gateway, Layout, claim, resolve_workspace

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


daemon_app = typer.Typer()
cli.register_daemon_command(daemon_app)


@pytest.fixture
def record(project: Path, monkeypatch: pytest.MonkeyPatch) -> Gateway:
    monkeypatch.setattr(client, "probe", lambda _: ("healthy", True))
    return Gateway(
        pid=os.getpid(),
        host="127.0.0.1",
        port=8080,
        project=str(project),
        workspace=str(resolve_workspace(None)),
        instance_id="a" * 32,
        started_at=1,
    )


def test_ready_owner_must_match_the_workspace_and_instance(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not even read a cached key on a stale or foreign listener."""
    layout = Layout.for_workspace(resolve_workspace(None), project=project)
    cache = Mock()
    monkeypatch.setattr(client, "read_local_auth_token", cache)
    monkeypatch.delenv("PENGUIN_API_KEYS")
    monkeypatch.setattr(client, "probe", lambda _: ("wrong_instance", False))
    with claim(layout, "::1", 8080) as owner:
        assert owner.url == "http://[::1]:8080"
        assert client._owner() == owner
        with pytest.raises(DaemonError, match="not ready"):
            client.connect_info()
        layout.request_stop(owner.instance_id)
        assert client._owner() is None
    assert client._owner() is None
    cache.assert_not_called()


def test_credential_selection_requires_ready_owner(
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_owner", lambda: record)
    cache = Mock(return_value="local-token")
    monkeypatch.setattr(client, "read_local_auth_token", cache)
    monkeypatch.setattr(client, "probe", lambda _: ("starting", False))
    with pytest.raises(DaemonError, match="not ready"):
        client.connect_info()
    monkeypatch.setattr(client, "probe", lambda _: ("healthy", True))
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
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_owner", lambda: record)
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
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_owner", lambda: record)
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
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planned restart can retry a read-only subscription, never a chat."""
    connections = []
    updated = replace(record, generation=record.generation + 1)
    states = [record, updated, None]
    monkeypatch.setattr(client, "_owner", Mock(side_effect=states))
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
    assert results == ["1", "2"]
    assert connections == [None, record.instance_id]
    delay.assert_awaited_once()


async def test_listener_does_not_follow_an_unrelated_owner(
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = replace(record, instance_id="b" * 32)
    monkeypatch.setattr(client, "_owner", lambda: new)
    assert not await client._wait_for_reload(record)
    with pytest.raises(DaemonError, match="instance changed"):
        async with client._exchange("deliveries.subscribe", owner=record.instance_id):
            pytest.fail("Credentials sent to a different supervisor")


def test_cli_listener(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()

    async def messages() -> AsyncIterator[dict[str, str]]:
        yield {"job_id": "pulse", "text": "done"}

    monkeypatch.setattr(cli, "deliveries", messages)
    assert runner.invoke(daemon_app, ["listen"]).stdout.strip() == "[pulse] done"
    data = runner.invoke(daemon_app, ["listen", "--json"])
    assert json.loads(data.stdout) == {"job_id": "pulse", "text": "done"}
    monkeypatch.setattr(cli, "deliveries", Mock(side_effect=DaemonError("offline")))
    assert runner.invoke(daemon_app, ["listen"]).exit_code == 1
    monkeypatch.setattr(cli, "deliveries", Mock(side_effect=KeyboardInterrupt()))
    assert runner.invoke(daemon_app, ["listen"]).exit_code == 0


def test_units_preserve_the_selected_environment(
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Path(record.project) / "project with 20% space"
    monkeypatch.setattr(sys, "executable", "/opt/My $folder/uv-python")
    layout = Layout.for_workspace(Path(record.workspace), project=project)
    systemd = render_units(layout, platform="linux", port=8080)[0].data.decode()
    assert 'ExecStart="/opt/My $$folder/uv-python"' in systemd
    assert '"penguin.daemon" "daemon" "run"' in systemd
    assert '20%% space"' in systemd
    assert "Restart=on-failure" in systemd and "operator-test-key" not in systemd
    launchd = plistlib.loads(render_units(layout, platform="darwin", port=8080)[0].data)
    assert launchd["RunAtLoad"] and not launchd["KeepAlive"]["SuccessfulExit"]
    assert launchd["ProgramArguments"] == [
        sys.executable,
        "-I",
        "-m",
        "penguin.daemon",
        "daemon",
        "run",
        "--host",
        "127.0.0.1",
        "--port",
        "8080",
        "--project",
        str(project.resolve()),
        "--workspace",
        record.workspace,
    ]
    monkeypatch.setattr(sys, "executable", "bad\npath")
    with pytest.raises(ValueError, match="Control characters"):
        render_units(layout, platform="linux")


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
    record: Gateway,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = CliRunner()
    ready = {**record.public_status(), "ready": True}
    monkeypatch.setattr(control, "start", lambda *args, **kw: ready)
    assert record.url in runner.invoke(daemon_app, ["start", "--port", "8080"]).stdout
    assert runner.invoke(daemon_app, ["start", "--port", "65536"]).exit_code != 0
    stopped = runner.invoke(daemon_app, ["status", "--json"])
    assert stopped.exit_code == 1 and json.loads(stopped.stdout)["status"] == "stopped"
    assert "already stopped" in runner.invoke(daemon_app, ["stop"]).stdout
    monkeypatch.setattr(
        control, "status", lambda layout: {**record.public_status(), "ready": True}
    )
    assert entrypoint.main(["daemon", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["port"] == 8080
    assert entrypoint._routes_to_cli(["schedule", "list"])
    assert entrypoint._routes_to_cli(["--daemon", "-p", "hello"])
    assert not entrypoint._routes_to_cli([])


def test_cli_diagnostics_and_browser_authorization(
    record: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    assert "stopped" in runner.invoke(daemon_app, ["status"]).stdout
    monkeypatch.setattr(
        control, "status", lambda layout: {**record.public_status(), "ready": True}
    )
    assert record.url in runner.invoke(daemon_app, ["status"]).stdout
    assert "ExecStart=" in runner.invoke(daemon_app, ["unit", "systemd"]).stdout
    layout = Layout.for_workspace(Path(record.workspace))
    layout.prepare()
    layout.log.write_text("first\nlast\n")
    assert runner.invoke(daemon_app, ["logs", "-n", "1"]).stdout.splitlines() == [
        "last"
    ]
    browser = Mock(return_value=True)
    monkeypatch.setattr(cli.webbrowser, "open", browser)
    monkeypatch.setattr(cli, "connect_info", lambda: (record, "local+token"))
    result = runner.invoke(daemon_app, ["dashboard"])
    browser.assert_called_once_with(f"{record.url}/dashboard#local_token=local%2Btoken")
    assert result.exit_code == 0 and not result.output
    browser.return_value = False
    result = runner.invoke(daemon_app, ["dashboard"])
    assert result.exit_code == 1 and "token" not in result.output
    for owner, method, command in (
        (cli, "connect_info", "dashboard"),
        (control, "start", "start"),
        (control, "stop", "stop"),
    ):
        monkeypatch.setattr(
            owner,
            method,
            Mock(
                side_effect=DaemonError("unavailable")
                if owner is cli
                else RuntimeError("unavailable")
            ),
        )
        result = runner.invoke(daemon_app, [command])
        assert result.exit_code == 1 and "unavailable" in result.stderr


def test_cli_chat_and_schedule_payloads(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    call = AsyncMock(return_value={"session_id": "reply", "text": "done"})
    monkeypatch.setattr(cli, "rpc", call)
    result = runner.invoke(
        daemon_app, ["chat", "-", "--agent", "qa", "--json"], input="prompt"
    )
    assert json.loads(result.stdout)["text"] == "done"
    call.assert_awaited_once_with(
        "chat", {"agent_id": "qa", "text": "prompt", "session_id": None}
    )
    result = runner.invoke(daemon_app, ["chat"], input="first\nsecond\n/exit\n")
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
    assert runner.invoke(cli.schedule_app, ["cancel", "a" * 32]).exit_code == 0
    call.assert_awaited_with("jobs.cancel", {"run_id": "a" * 32})
    assert (
        "Removed pulse" in runner.invoke(cli.schedule_app, ["remove", "pulse"]).stdout
    )
    call.assert_awaited_with("jobs.remove", {"id": "pulse"})
    assert runner.invoke(daemon_app, ["chat"], input="").exit_code == 0
    call.side_effect = DaemonError("offline")
    result = runner.invoke(cli.schedule_app, ["list"])
    assert result.exit_code == 1 and "offline" in result.stderr
