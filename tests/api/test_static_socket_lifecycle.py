"""The shipped static clients release outstanding work, even on auth failure."""

from __future__ import annotations

import runpy
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from penguin.web import server


@pytest.mark.parametrize("name", ["static_socket_lifecycle", "static_chat_markdown"])
def test_static_chat_and_dashboard(name: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Requires Node to execute the shipped JavaScript")
    script = Path(__file__).with_name(f"{name}.cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)


@pytest.mark.parametrize("module", ["penguin.run_web", "tests.run_server"])
def test_legacy_server_uses_canonical_entrypoint(
    monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    run = Mock(return_value=7)
    monkeypatch.setattr(server, "main", run)
    with pytest.raises(SystemExit) as signal:
        runpy.run_module(module, run_name="__main__")
    assert signal.value.code == 7
    run.assert_called_once_with()
    for key in ("HOST", "PORT", "DEBUG"):
        monkeypatch.delenv(key, raising=False)
    assert server._resolve_runtime_settings([]) == ("127.0.0.1", 9000, False)
