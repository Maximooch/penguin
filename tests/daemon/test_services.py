"""Render native units and verify lifecycle through a recording fake manager."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path
from typing import Any

import pytest

from penguin.cli.entrypoint import main
from penguin.daemon import services
from penguin.daemon.state import DEFAULT_PORT, Layout, claim


@pytest.fixture(autouse=True)
def native(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """No test may bootstrap a real unit on the host."""
    calls = []
    loaded = set()

    def record(*command: str, **_kwargs: Any) -> bool:
        calls.append(command)
        if command[1] == "print":
            return command[-1] in loaded
        if command[1] == "bootstrap":
            loaded.add(command[2] + "/" + Path(command[3]).stem)
        if command[1] == "bootout":
            loaded.remove(command[-1])
        return True

    if not hasattr(os, "getuid"):
        monkeypatch.setattr(os, "getuid", lambda: 123, raising=False)
    monkeypatch.setattr(services, "_native", record)
    return calls


def test_launch_agent_and_timer_do_not_embed_credentials(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_API_KEYS", "sensitive")
    monkeypatch.setenv("DEBUG", "true")
    gateway, nightly = services.render_units(
        layout, platform="darwin", maintenance=True
    )
    assert gateway.name == "ai.penguin.gateway"
    data = plistlib.loads(gateway.data)
    assert data["Label"] == gateway.name
    assert data["RunAtLoad"] and data["KeepAlive"] == {"SuccessfulExit": False}
    assert data["ProgramArguments"][1:] == [
        "-I",
        "-m",
        "penguin.daemon",
        "daemon",
        "run",
        "--host",
        "127.0.0.1",
        "--port",
        "18789",
        "--workspace",
        str(layout.workspace),
    ]
    assert data["Umask"] == 0o077
    assert b"sensitive" not in gateway.data and b"DEBUG" not in gateway.data
    job = plistlib.loads(nightly.data)
    assert "RunAtLoad" not in job and "KeepAlive" not in job
    assert job["StartCalendarInterval"] == {"Hour": 3, "Minute": 15}
    assert "maintenance" in job["ProgramArguments"]


def test_systemd_limits_and_literal_path_escaping(layout: Layout) -> None:
    layout = Layout.for_workspace(layout.workspace / "space $secret %n")
    gateway, maintenance, timer = services.render_units(
        layout, platform="linux", port=19001, maintenance=True
    )
    text = gateway.data.decode()
    assert 'space $$secret %%n"' in text
    assert '"--port" "19001"' in text
    assert "Restart=on-failure" in text and "RestartSec=5s" in text
    assert "UMask=0077" in text
    assert b"Type=oneshot" in maintenance.data and not maintenance.enable
    assert b"Persistent=true" in timer.data
    assert b"Unit=penguin-maintenance.service" in timer.data
    with pytest.raises(ValueError, match="Control characters"):
        services.render_units(
            Layout(layout.workspace / "a\nExecStart=bad", layout.directory),
            platform="linux",
        )


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_explicit_install_and_uninstall_only_manage_matching_files(
    layout: Layout, platform: str, native: list[tuple[str, ...]]
) -> None:
    options = dict(platform=platform, dry_run=False)
    units = services.render_units(layout, platform=platform, maintenance=True)
    services.manage(layout, install=True, maintenance=True, **options)
    services.manage(layout, install=True, maintenance=True, **options)
    assert all(unit.path.read_bytes() == unit.data for unit in units)
    if platform == "linux":
        assert all(
            command[:2] == ("/usr/bin/systemctl", "--user") for command in native
        )
        assert not any(
            command[-1] == "penguin-maintenance.service" for command in native
        )
    else:
        assert len([command for command in native if command[1] == "bootstrap"]) == 2
        assert all(command[2].startswith(f"gui/{os.getuid()}") for command in native)
    with pytest.raises(RuntimeError, match="different-workspace"):
        services.manage(
            Layout.for_workspace(layout.workspace / "other"), install=False, **options
        )
    with pytest.raises(RuntimeError, match="before changing"):
        services.manage(layout, install=True, port=18800, **options)
    services.manage(layout, install=False, **options)
    assert not any(unit.path.exists() for unit in units)
    assert "Removed 0 " in services.manage(layout, install=False, **options)
    assert any("disable" in cmd or "bootout" in cmd for cmd in native)


def test_unmanaged_unit_cannot_be_replaced_or_removed(
    layout: Layout, native: list[tuple[str, ...]]
) -> None:
    [unit] = services.render_units(layout, platform="linux")
    unit.path.parent.mkdir(parents=True)
    unit.path.write_bytes(b"other application")
    for install in (True, False):
        with pytest.raises(RuntimeError, match="unmanaged"):
            services.manage(layout, install=install, platform="linux", dry_run=False)
    assert unit.path.read_bytes() == b"other application"
    assert not native


def test_rollback_retains_preexisting_unit(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    options = dict(platform="linux", install=True, dry_run=False)
    services.manage(layout, **options)
    gateway, service, timer = services.render_units(
        layout, platform="linux", maintenance=True
    )

    def fail(*command: str) -> bool:
        if "enable" in command and command[-1] == timer.name:
            raise RuntimeError("timer activation failed")
        return True

    monkeypatch.setattr(services, "_native", fail)
    with pytest.raises(RuntimeError, match="timer activation"):
        services.manage(layout, maintenance=True, **options)
    assert gateway.path.read_bytes() == gateway.data
    assert not timer.path.exists() and not service.path.exists()


def test_install_cannot_compete_with_standalone_process(
    layout: Layout, native: list[tuple[str, ...]]
) -> None:
    with (
        claim(layout, "127.0.0.1", DEFAULT_PORT),
        pytest.raises(RuntimeError, match="standalone"),
    ):
        services.manage(layout, install=True, platform="linux", dry_run=False)
    assert not native


def test_service_cli_preview_cannot_register_or_write(
    layout: Layout, native: list[tuple[str, ...]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["service", "install", "--dry-run", "--platform", "linux"]) == 0
    assert "Restart=on-failure" in capsys.readouterr().out
    assert main(["service", "install", "--platform", "darwin"]) == 1
    assert not native
    assert not layout.directory.exists()
    assert not services.render_units(layout, platform="linux")[0].path.exists()
