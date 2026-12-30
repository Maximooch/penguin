"""Render user services without installing or enabling them."""

from __future__ import annotations

import plistlib
import sys
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["render_unit"]


def _systemd_value(value: str) -> str:
    """Escape unit specifiers without quoting single-path directives."""
    if any(ord(char) < 32 for char in value):
        raise ValueError("Service paths cannot contain control characters")
    return value.replace("%", "%%")


def _systemd_argument(value: str) -> str:
    """Quote one ExecStart argument including spaces and literal dollar signs."""
    value = _systemd_value(value).replace("$", "$$")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_unit(kind: Literal["systemd", "launchd"], port: int, project: Path) -> str:
    """Generate a foreground user service bound to this Python environment."""
    argv = [sys.executable, "-P", "-m", "penguin.daemon", str(port)]
    cwd = str(project.resolve())
    if kind == "launchd":
        return plistlib.dumps(
            {
                "Label": "dev.penguin.gateway",
                "ProgramArguments": argv,
                "WorkingDirectory": cwd,
                "RunAtLoad": True,
                "KeepAlive": {"SuccessfulExit": False},
            }
        ).decode()
    command = " ".join(_systemd_argument(arg) for arg in argv)
    return (
        "[Unit]\nDescription=Penguin gateway\n\n[Service]\nType=simple\n"
        f"WorkingDirectory={_systemd_value(cwd)}\nExecStart={command}\n"
        "Restart=on-failure\nRestartSec=5\nKillMode=mixed\nTimeoutStopSec=35\n"
        "\n[Install]\nWantedBy=default.target\n"
    )
