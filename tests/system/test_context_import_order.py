"""A warm test process must not hide an import cycle in context discovery."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_MODULES = (
    "penguin.prompt.builder",
    "penguin.security.scoped_paths",
    "penguin.system.context_loader",
    "penguin.system.conversation",
    "penguin.tools.core.project_analysis",
    "penguin.tools.core.grep_search",
)


@pytest.mark.parametrize("first", _MODULES)
def test_cold_context_imports(first: str, tmp_path: Path) -> None:
    env = os.environ.copy()
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        env[key] = str(tmp_path)
    env["PENGUIN_WORKSPACE"] = str(tmp_path / "workspace")
    env["PENGUIN_PROVIDER_CREDENTIALS_STORE"] = str(tmp_path / "credentials.json")
    env["PENGUIN_PROVIDER_AUTH_STORE"] = str(tmp_path / "auth.json")
    env["PENGUIN_PROVIDER_CATALOG_BACKGROUND"] = "0"
    code = (
        "from importlib import import_module\n"
        f"for name in {(first, *_MODULES)!r}:\n"
        "    import_module(name)\n"
        "from penguin.system import ConversationSystem\n"
        "assert ConversationSystem.__name__ == 'ConversationSystem'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        timeout=45,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stderr
