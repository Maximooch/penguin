"""Exercise the installed headless context controls without an API server."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--help"], ["Usage", "project", "config"]),
        (["prompt", "--help"], ["penguin prompt", "options", "get", "set"]),
        (["prompt", "set", "--help"], ["--work-mode", "--overlay", "--if-revision"]),
    ],
)
def test_headless_context_help(
    tmp_path: Path, args: list[str], expected: list[str]
) -> None:
    """Resolve the CLI from an unrelated caller directory and exit before setup."""
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PENGUIN_WORKSPACE": str(tmp_path / "workspace"),
        "NO_COLOR": "1",
        "COLUMNS": "120",
        "PYTHONUTF8": "1",
    }
    result = subprocess.run(
        [sys.executable, "-m", "penguin.cli", *args],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        env=env,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert all(text in result.stdout for text in expected), result.stdout
    assert not (tmp_path / ".penguin").exists()


def test_cli_application_identity() -> None:
    """Import order cannot construct a second command registry."""
    from penguin import PenguinCLI, get_cli_app
    from penguin.cli import cli_app
    from penguin.cli.cli import app

    assert cli_app is app
    assert get_cli_app() is app
    assert PenguinCLI().app is app
