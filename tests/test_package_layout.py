"""Fresh interpreters exercise import order and module boundaries."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "first",
    [
        "from penguin import config",
        "import penguin.config as config",
        "from penguin.plugin_config_module import Config\nfrom penguin import config",
    ],
)
def test_module_identity_and_search_path(tmp_path: Path, first: str) -> None:
    """A caller's top-level modules must never stand in for Penguin modules."""
    for name in ("config", "core", "engine"):
        (tmp_path / f"{name}.py").write_text(
            'raise AssertionError("ambiguous import")\n', encoding="utf-8"
        )
    program = f"""
import os
import sys
import importlib
from pathlib import Path
before = sys.path[:]
import penguin
assert sys.path == before
source = Path(os.environ["PYTHONPATH"]) / "penguin"
assert Path(penguin.__file__).resolve().parent == source
assert "penguin.config" not in sys.modules
assert "penguin.core" not in sys.modules
assert "penguin.cli" not in sys.modules
assert "PenguinAgentAsync" in dir(penguin)
assert "penguin.agent" not in sys.modules
{first}
from penguin import config as second
from penguin.plugin_config_module import Config, load_config
from penguin.local_task import manager
from penguin import workspace
assert config is second is importlib.import_module("penguin.config")
assert Config is config.Config
assert load_config is config.load_config
assert isinstance(config.config, dict)
assert manager.WORKSPACE_PATH == workspace.WORKSPACE_PATH == config.WORKSPACE_PATH
assert "penguin.penguin" not in sys.modules
assert not any(Path(p).resolve() == Path(penguin.__file__).parent for p in sys.path)
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        env={
            **os.environ,
            "PYTHONPATH": str(_ROOT),
            "PYTHONUTF8": "1",
            "PENGUIN_WORKSPACE": str(tmp_path / "workspace"),
        },
        cwd=tmp_path,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_checkout_config_is_explicit_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A checkout-root config only loads if explicitly selected by the caller."""
    from penguin import config

    candidate = tmp_path / "config.yml"
    candidate.write_text(
        "diagnostics:\n  max_context_tokens: 345679\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "get_project_root", lambda: tmp_path)
    monkeypatch.delenv("PENGUIN_CONFIG_PATH", raising=False)
    assert (
        config.load_config().get("diagnostics", {}).get("max_context_tokens") != 345679
    )
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(candidate))
    assert config.load_config()["diagnostics"]["max_context_tokens"] == 345679


def test_echo_server_address_and_transport() -> None:
    """The example has no import-time listener and accepts a host and port."""
    pytest.importorskip("mcp.server.fastmcp")
    from penguin.integrations.mcp import echo, run_echo_server

    server = echo.create_echo_server("127.0.0.1", 18446)
    assert server.settings.host == "127.0.0.1"
    assert server.settings.port == 18446
    with patch.object(echo, "create_echo_server", return_value=server) as make:
        with patch.object(server, "run") as run:
            run_echo_server.main(["--host", "127.0.0.1", "--port", "18446"])
    make.assert_called_once_with("127.0.0.1", 18446)
    run.assert_called_once_with(transport="streamable-http")
