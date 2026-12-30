"""Environment, argument and path contracts for selective test execution."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from penguin.system.tool_environment import (
    build_tool_environment,
    tool_environment_scope,
)
from penguin.tools import test_selector
from penguin.tools.test_selector.__main__ import main

if TYPE_CHECKING:
    from pathlib import Path


def test_hosted_selector_filters_git_and_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_TOOL_ENVIRONMENT", "hosted")
    monkeypatch.setenv("SERVER_ONLY", "synthetic-secret")
    monkeypatch.chdir(tmp_path)
    test = tmp_path / "tests" / "test_two words.py"
    test.parent.mkdir()
    test.touch()
    calls = []

    def run(command, *, env, **kwargs):
        calls.append(command)
        assert env == build_tool_environment()
        assert env["TRUSTED_LABEL"] == "selector"
        assert "SERVER_ONLY" not in env
        return SimpleNamespace(stdout="tests/test_two words.py\0", returncode=0)

    monkeypatch.setattr(test_selector.subprocess, "run", run)
    with tool_environment_scope({"TRUSTED_LABEL": "selector"}):
        assert main(["--base", "HEAD~1", "--run"]) == 0
    assert len(calls) == 3
    assert calls[0][-3:] == ["--end-of-options", "HEAD~1", "--"]
    assert "ls-files" in calls[1]
    assert calls[2][-1] == "tests/test_two words.py"


def test_selector_rejects_free_form_git_options(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Git revision"):
        test_selector.changed_files_from_git(tmp_path, base_ref="--help")


def test_direct_path_is_relative_and_portable(tmp_path: Path) -> None:
    case = tmp_path / "tests" / "test_direct.py"
    case.parent.mkdir()
    case.touch()
    result = test_selector.select_impacted_tests(
        tmp_path, changed_files=[str(case.relative_to(tmp_path))]
    )
    assert result.selected_tests == ["tests/test_direct.py"]
    assert result.reasons == {"tests/test_direct.py": ["changed_test_file"]}
