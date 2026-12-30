"""Contracts for the runtime modules and data files shipped in Penguin."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import tomllib

from penguin.utils.errors import PenguinError, TaskExecutionError

_ROOT = Path(__file__).resolve().parents[1]


def test_runtime_selector_module(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "penguin.tools.test_selector", "--help"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(_ROOT)},
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "--base" in result.stdout and "--run" in result.stdout


def test_runtime_data_source_and_wheel_agree() -> None:
    manifest = (_ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
    setup = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    files = setup["tool"]["setuptools"]["package-data"]["penguin"]
    assert not setup["tool"]["setuptools"]["include-package-data"]
    assert set(files) == {
        line.removeprefix("include penguin/")
        for line in manifest
        if line.startswith("include penguin/")
    }
    assert "config.example.yml" in files and "config.yml" not in files
    assert "web/static/index.html" in files and "cli/commands.yml" in files
    for name in files:
        assert "*" not in name or name.startswith("bundled_skills/")
        assert list((_ROOT / "penguin").glob(name)), name


def test_library_tree_contains_no_test_scripts() -> None:
    package = _ROOT / "penguin"
    assert not [
        str(file.relative_to(package))
        for pattern in ("test_*.py", "*_test.py")
        for file in package.rglob(pattern)
        if file.is_file() and (file.parent / "__init__.py").exists()
    ]


def test_penguin_exceptions_are_serializable() -> None:
    error = TaskExecutionError("synthetic failure", details={"operation": "read"})
    assert isinstance(error, PenguinError)
    report = json.loads(json.dumps(error.to_dict()))
    assert report["message"] == "synthetic failure"
    assert report["details"] == {"operation": "read"}
    assert report["code"] and report["suggested_action"]
