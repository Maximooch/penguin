"""Gateway lease, readiness, restart, stop and rotation behavior."""

from __future__ import annotations

import json
import multiprocessing
import os
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.cli.entrypoint import main
from penguin.daemon import control
from penguin.daemon.gateway import INSTANCE_HEADER
from penguin.daemon.state import (
    DEFAULT_PORT,
    GatewayBusy,
    Layout,
    claim,
    exclusive,
    gateway_owner,
)

_HOST = "127.0.0.1"


def _crashing_owner(layout: Layout) -> None:
    with claim(layout, _HOST, DEFAULT_PORT):
        # A real process exit, with no chance to run the claim's finally block.
        os._exit(17)


def test_real_process_crash_leaves_no_live_lease(layout: Layout) -> None:
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=_crashing_owner, args=(layout,))
    process.start()
    try:
        # Exit 17 is only reachable inside the claim. A second semaphore
        # introduces a Windows handle lifetime unrelated to the lease.
        process.join(30)
        assert process.exitcode == 17
        assert layout.pid.is_file()
        assert control.status(layout)["status"] == "stopped"
        assert not control.stop(layout, timeout=1)
        with claim(layout, _HOST, DEFAULT_PORT) as owner:
            assert gateway_owner(layout) == owner
            assert owner.pid == os.getpid()
        assert not layout.pid.exists()
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)


def test_second_owner_and_stale_stop_cannot_replace_a_running_instance(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    with claim(layout, _HOST, DEFAULT_PORT) as first:
        with pytest.raises(GatewayBusy), claim(layout, _HOST, DEFAULT_PORT + 1):
            pytest.fail("Duplicate acquired an active workspace")
        assert gateway_owner(layout) == first
        with pytest.raises(GatewayBusy):
            control.start(layout, _HOST, DEFAULT_PORT + 1, timeout=1)
        monkeypatch.setattr(control, "probe", lambda _: ("healthy", True))
        assert control.start(layout, _HOST, DEFAULT_PORT, timeout=1)["ready"]
    layout.request_stop(first.instance_id)
    with claim(layout, _HOST, DEFAULT_PORT) as second:
        assert first.instance_id != second.instance_id
        assert not layout.stop_requested(second.instance_id)
        with pytest.raises(TimeoutError):
            control.stop(layout, timeout=0.01)
        assert layout.stop_requested(second.instance_id)
    assert not layout.stop.exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"host": "external.example"},
        {"pid": -1},
        {"port": True},
        {"instance_id": "\n" * 32},
        {"workspace": "wrong"},
        {"started_at": float("nan")},
    ],
)
def test_malformed_live_record_is_never_contacted_or_signalled(
    layout: Layout, bad: dict[str, Any]
) -> None:
    with claim(layout, _HOST, DEFAULT_PORT):
        payload = json.loads(layout.pid.read_bytes())
        layout.pid.write_text(json.dumps({**payload, **bad}), encoding="utf-8")
        assert control.status(layout)["status"] == "initializing"
        with pytest.raises(GatewayBusy):
            control.stop(layout, timeout=1)
        assert not layout.stop.exists()


def test_hardlinked_logs_and_locks_are_not_followed(layout: Layout) -> None:
    layout.prepare()
    secret = layout.directory / "private"
    secret.write_text("do not print", encoding="utf-8")
    layout.log.hardlink_to(secret)
    with pytest.raises(OSError):
        list(control.log_lines(layout, count=5, follow=False))
    layout.lock.hardlink_to(secret)
    with pytest.raises(OSError), exclusive(layout.lock):
        pytest.fail("Took an unrelated lock")


@pytest.mark.parametrize(
    ("status_code", "same_instance", "body", "expected"),
    [
        (200, True, {"status": "starting", "ready": False}, ("starting", False)),
        (503, True, {"status": "failed", "ready": False}, ("failed", False)),
        (200, False, {"status": "healthy", "ready": True}, ("wrong_instance", False)),
        (200, True, {"status": "healthy"}, ("unready", False)),
        (503, True, {"status": "healthy", "ready": True}, ("unready", False)),
        (200, True, {"status": "healthy", "ready": True}, ("healthy", True)),
        (200, True, {"status": "degraded", "ready": True}, ("degraded", True)),
        (200, True, {"service": "other", "ready": True}, ("invalid_health", False)),
    ],
)
def test_probe_uses_the_correct_boot_and_readiness_contract(
    layout: Layout,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    same_instance: bool,
    body: dict[str, Any],
    expected: tuple[str, bool],
) -> None:
    with claim(layout, _HOST, DEFAULT_PORT) as owner:

        def get_header(name: str) -> str:
            assert name == INSTANCE_HEADER
            return owner.instance_id if same_instance else "wrong"

        response = SimpleNamespace(
            status=status_code,
            getheader=get_header,
            read=lambda limit: json.dumps({"service": "penguin", **body}).encode()[
                :limit
            ],
        )
        connection = SimpleNamespace(
            request=lambda *args, **kwargs: None,
            getresponse=lambda: response,
            close=lambda: None,
        )
        monkeypatch.setattr(
            control.http.client, "HTTPConnection", lambda *a, **k: connection
        )
        assert control.probe(owner) == expected


def test_start_timeout_marks_only_the_child_launch(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    launches = []

    def launch(*args: Any) -> SimpleNamespace:
        launches.append(args[-1])
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(control, "_launch", launch)
    with pytest.raises(TimeoutError):
        control.start(layout, _HOST, DEFAULT_PORT, timeout=0.01)
    assert layout.stop_requested(launches[0])


def test_launch_uses_installed_interpreter_without_shell(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(
        control.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw))
    )
    control._launch(layout, _HOST, DEFAULT_PORT, "123")
    [(argv, options)] = calls
    assert argv[1:6] == ["-I", "-m", "penguin.daemon", "daemon", "run"]
    assert argv[-2:] == ["--workspace", str(layout.workspace)]
    assert not options.get("shell")
    assert options["env"]["PENGUIN_DAEMON_LAUNCH_ID"] == "123"
    assert options["cwd"] == layout.workspace
    assert options.get("start_new_session") or options.get("creationflags")


def test_logs_follow_rotation_and_truncation(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout.prepare()
    layout.log.write_bytes(b"first\nlast\n")

    def rotate(_: float) -> None:
        if not layout.log.with_suffix(".1").exists():
            layout.log.rename(layout.log.with_suffix(".1"))
            layout.log.write_bytes(b"rotated\n")
        else:
            layout.log.write_bytes(b"new\n")

    monkeypatch.setattr(control.time, "sleep", rotate)
    rows = control.log_lines(layout, count=1, follow=True)
    assert [next(rows) for _ in range(3)] == ["last\n", "rotated\n", "new\n"]


def test_status_and_stop_are_idempotent_from_both_cli_aliases(
    layout: Layout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["daemon", "status", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "stopped"
    assert main(["cli", "daemon", "stop"]) == 0
    assert not layout.directory.exists()


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--host", "0.0.0.0"],
        ["run", "--host", "local.example"],
        ["start", "--port", "0"],
        ["start", "--timeout", "inf"],
        ["logs", "--lines", "-1"],
    ],
)
def test_bad_cli_settings_cannot_start_a_server(
    layout: Layout, args: list[str]
) -> None:
    assert main(["daemon", *args]) == 1
    assert not layout.directory.exists()
