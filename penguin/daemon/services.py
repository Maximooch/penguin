"""Render and explicitly manage per-user launchd and systemd supervision."""

from __future__ import annotations

import logging
import os
import plistlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

from penguin.daemon.control import daemon_command
from penguin.daemon.state import (
    DEFAULT_PORT,
    Layout,
    gateway_owner,
    indirect,
    normalize_host,
    validate_port,
)

__all__ = ["Unit", "manage", "render_units"]
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Unit:
    """A managed user unit. The maintenance service runs only via its timer."""

    path: Path
    name: str
    data: bytes
    enable: bool = True


def _mark(layout: Layout) -> str:
    return f"Managed by Penguin v1 for workspace {layout.directory.name}"


def _quoted(value: str, *, argument: bool = True) -> str:
    """Protect one systemd literal from word, specifier and variable expansion."""
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if argument:
        value = value.replace("$", "$$")
    return f'"{value}"'


def _systemd(layout: Layout, command: list[str], *, gateway: bool) -> list[Unit]:
    base = os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config"
    directory = Path(base).expanduser() / "systemd" / "user"
    name = "penguin-gateway.service" if gateway else "penguin-maintenance.service"
    marker = f"# {_mark(layout)}\n"
    environment = f"PENGUIN_DAEMON_HOME={layout.directory.parent}"
    label = "gateway" if gateway else "maintenance"
    content = (
        f"{marker}[Unit]\nDescription=Penguin {label}\n"
        "\n[Service]\nUMask=0077\n"
        f"Environment={_quoted(environment, argument=False)}\n"
        f"ExecStart={' '.join(_quoted(arg) for arg in command)}\n"
    )
    if gateway:
        content += (
            "Restart=on-failure\nRestartSec=5s\nKillMode=mixed\nTimeoutStopSec=60s\n"
            "\n[Install]\nWantedBy=default.target\n"
        )
        return [Unit(directory / name, name, content.encode())]
    content += "Type=oneshot\n"
    timer_name = "penguin-maintenance.timer"
    timer = (
        f"{marker}[Unit]\nDescription=Nightly Penguin maintenance\n"
        "\n[Timer]\nOnCalendar=*-*-* 03:15:00\nPersistent=true\n"
        f"Unit={name}\n\n[Install]\nWantedBy=timers.target\n"
    )
    return [
        Unit(directory / name, name, content.encode(), enable=False),
        Unit(directory / timer_name, timer_name, timer.encode()),
    ]


def _launchd(layout: Layout, command: list[str], *, gateway: bool) -> Unit:
    name = "ai.penguin.gateway" if gateway else "ai.penguin.maintenance"
    directory = Path.home() / "Library" / "LaunchAgents"
    fields = {
        "Label": name,
        "ProgramArguments": command,
        "EnvironmentVariables": {"PENGUIN_DAEMON_HOME": str(layout.directory.parent)},
        "Umask": 0o077,
        "ProcessType": "Background",
    }
    if gateway:
        fields.update(
            RunAtLoad=True,
            KeepAlive={"SuccessfulExit": False},
            ThrottleInterval=5,
            ExitTimeOut=60,
        )
    else:
        fields["StartCalendarInterval"] = {"Hour": 3, "Minute": 15}
    # Keep ownership out of ProgramArguments, where it could change behavior.
    marker = f"<!-- {_mark(layout)} -->\n".encode()
    data = plistlib.dumps(fields).replace(b"<plist ", marker + b"<plist ", 1)
    return Unit(directory / f"{name}.plist", name, data)


def render_units(
    layout: Layout,
    *,
    platform: str,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    maintenance: bool = False,
) -> list[Unit]:
    """Generate service-manager input without touching the filesystem."""
    if platform not in {"linux", "darwin"}:
        raise ValueError(
            "User services require Linux or macOS. Use daemon start on this platform"
        )
    commands = [
        daemon_command(
            layout.workspace,
            "daemon",
            "run",
            "--host",
            normalize_host(host),
            "--port",
            str(validate_port(port)),
            *layout.project_args,
        )
    ]
    if maintenance:
        commands.append(daemon_command(layout.workspace, "maintenance", "run"))
    units = []
    for index, command in enumerate(commands):
        if any(
            any(ord(char) < 32 or ord(char) == 127 for char in value)
            for value in (*command, str(layout.directory))
        ):
            raise ValueError("Control characters are not permitted in service paths")
        if platform == "linux":
            units.extend(_systemd(layout, command, gateway=index == 0))
        else:
            units.append(_launchd(layout, command, gateway=index == 0))
    return units


def _native(*command: str, check: bool = True) -> bool:
    try:
        result = subprocess.run(
            list(command),
            check=check,
            capture_output=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"User service command failed: {command[0]} {command[1]}"
        ) from exc
    return result.returncode == 0


def _toggle(unit: Unit, *, platform: str, enable: bool) -> None:
    if not unit.enable:
        return
    if platform == "linux":
        _native(
            "/usr/bin/systemctl",
            "--user",
            "enable" if enable else "disable",
            "--now",
            unit.name,
        )
        return
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{unit.name}"
    loaded = _native("/bin/launchctl", "print", target, check=False)
    if enable and not loaded:
        _native("/bin/launchctl", "bootstrap", domain, str(unit.path))
    if enable and loaded and unit.name == "ai.penguin.gateway":
        _native("/bin/launchctl", "kickstart", target)
    if not enable and loaded:
        _native("/bin/launchctl", "bootout", target)


def _reload(platform: str) -> None:
    if platform == "linux":
        _native("/usr/bin/systemctl", "--user", "daemon-reload")


def _create(unit: Unit) -> None:
    unit.path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(unit.path, flags, 0o600), "wb") as stream:
        try:
            stream.write(unit.data)
            stream.flush()
        except OSError:
            stream.close()
            unit.path.unlink(missing_ok=True)
            raise


def manage(
    layout: Layout,
    *,
    install: bool,
    platform: str,
    dry_run: bool,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    maintenance: bool = False,
) -> str:
    """Install explicitly, or uninstall only matching Penguin-managed units."""
    units = render_units(
        layout,
        platform=platform,
        host=host,
        port=port,
        maintenance=maintenance or not install,
    )
    if dry_run:
        if install:
            return "\n".join(f"{unit.path}\n{unit.data.decode()}" for unit in units)
        return "\n".join(
            f"Check ownership before removing {unit.path}" for unit in units
        )

    existing = []
    for unit in units:
        if indirect(unit.path) or indirect(unit.path.parent):
            raise RuntimeError(f"Refusing indirect service path {unit.path}")
        if unit.path.exists():
            if not unit.path.is_file():
                raise RuntimeError(f"Invalid service path {unit.path}")
            data = unit.path.read_bytes()
            if _mark(layout).encode() not in data:
                raise RuntimeError(
                    f"Refusing unmanaged or different-workspace service {unit.path}"
                )
            if install and data != unit.data:
                raise RuntimeError(
                    f"Uninstall the existing service before changing {unit.path}"
                )
            existing.append(unit)

    if not install:
        for unit in reversed(existing):
            _toggle(unit, platform=platform, enable=False)
        for unit in existing:
            unit.path.unlink()
        if existing:
            _reload(platform)
        return f"Removed {len(existing)} user service file(s)"

    if units[0] not in existing and gateway_owner(layout) is not None:
        raise RuntimeError("Stop the standalone daemon before installing a service")
    created = []
    try:
        for unit in units:
            if unit not in existing:
                _create(unit)
                created.append(unit)
        _reload(platform)
        for unit in units:
            _toggle(unit, platform=platform, enable=True)
    except (OSError, RuntimeError):
        # Do not remove any pre-existing service or another workspace's unit.
        for unit in reversed(created):
            try:
                _toggle(unit, platform=platform, enable=False)
            except RuntimeError:
                logger.warning("Unable to disable %s during rollback", unit.name)
            if unit.path.is_file() and unit.path.read_bytes() == unit.data:
                unit.path.unlink()
        raise
    return f"Installed user services for {layout.workspace}"
