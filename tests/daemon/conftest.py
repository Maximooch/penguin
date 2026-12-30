"""Isolate every daemon, service and maintenance state file."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from penguin.daemon.state import Layout

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    """Ensure a test can never target the developer's actual home or service files."""
    home = tmp_path / "test home"
    workspace = tmp_path / "workspace"
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(home / "runtime"))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(workspace))
    monkeypatch.setenv("PENGUIN_LOCAL_AUTH_CACHE_DIR", str(home / "auth"))
    monkeypatch.delenv("PENGUIN_DAEMON_PORT", raising=False)
    monkeypatch.delenv("PENGUIN_DAEMON_LAUNCH_ID", raising=False)
    monkeypatch.delenv("PENGUIN_RUNTIME_EVENT_LEDGER_PATH", raising=False)
    return Layout.for_workspace(workspace)
