"""CLI startup binds exactly the requested project and workspace."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.cli.environment import bind_roots, configure_roots


@pytest.fixture(autouse=True)
def isolated_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    module = importlib.import_module("penguin.config")
    monkeypatch.setattr(module, "WORKSPACE_PATH", tmp_path / "previous")
    for key in ("CWD", "WORKSPACE", "PROJECT_ROOT", "WRITE_ROOT"):
        monkeypatch.setenv(f"PENGUIN_{key}", "stale")


@pytest.mark.parametrize("mode", [None, "project", "workspace", "WORKSPACE"])
def test_preconfigure_is_idempotent(tmp_path: Path, mode: str | None) -> None:
    project = tmp_path / "checkout"
    project.mkdir()
    workspace = tmp_path / "separate"
    for identifier in ("checkout", str(project)):
        for _ in range(2):
            assert configure_roots("separate", identifier, mode) == (project, workspace)
            assert Path.cwd() == tmp_path
            assert os.environ["PENGUIN_WORKSPACE"] == str(workspace)
            assert os.environ["PENGUIN_PROJECT_ROOT"] == str(project)
            expected = workspace if mode and mode.lower() == "workspace" else project
            assert os.environ["PENGUIN_CWD"] == str(expected)
    assert configure_roots(workspace, None, None) == (None, workspace)
    assert "PENGUIN_PROJECT_ROOT" not in os.environ
    assert os.environ["PENGUIN_CWD"] == str(tmp_path)


def test_reject_invalid_root_before_environment_changes(tmp_path: Path) -> None:
    file = tmp_path / "ordinary"
    file.write_text("content", encoding="utf-8")
    for workspace, project, root in (
        (tmp_path, None, "other"),
        (file, None, "project"),
        (tmp_path, str(file), "workspace"),
        (tmp_path, str(tmp_path / "missing"), None),
    ):
        with pytest.raises(ValueError):
            configure_roots(workspace, project, root)
    assert os.environ["PENGUIN_CWD"] == "stale"
    assert os.environ["PENGUIN_PROJECT_ROOT"] == "stale"


def test_workspace_project_alias_cannot_redirect_to_another_directory(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "work"
    alias = workspace / "projects" / "alias"
    alias.parent.mkdir(parents=True)
    outside = tmp_path / "external"
    outside.mkdir()
    try:
        alias.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("This environment cannot create directory symlinks")
    with pytest.raises(ValueError, match="outside"):
        configure_roots(workspace, "alias", None)
    assert configure_roots(workspace, str(outside), None) == (outside, workspace)


async def test_bind_project_alias_and_execute_from_workspace(tmp_path: Path) -> None:
    path = tmp_path / "projects" / "work"
    path.mkdir(parents=True)
    directory, _ = configure_roots(tmp_path, "work", "workspace")
    tools = Mock()
    await bind_roots(None, tools, "work", directory, "workspace")
    tools.set_project_root.assert_called_once_with(path)
    tools.set_execution_root.assert_called_once_with("workspace")


@pytest.mark.parametrize("by_id", [True, False])
async def test_bind_saved_project(tmp_path: Path, by_id: bool) -> None:
    tools = Mock()
    project = SimpleNamespace(name="work", workspace_path=tmp_path)
    manager = SimpleNamespace(
        get_project_async=AsyncMock(return_value=project if by_id else None),
        list_projects_async=AsyncMock(return_value=[project]),
    )
    core = SimpleNamespace(project_manager=manager)
    await bind_roots(core, tools, "work", None, None)
    tools.set_project_root.assert_called_once_with(tmp_path)
    tools.set_execution_root.assert_not_called()


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_unknown_ambiguous_or_missing_project_never_binds_default(
    tmp_path: Path, count: int
) -> None:
    tools = Mock()
    project = SimpleNamespace(name="work", workspace_path=tmp_path / "gone")
    manager = SimpleNamespace(
        get_project_async=AsyncMock(return_value=None),
        list_projects_async=AsyncMock(return_value=[project] * count),
    )
    with pytest.raises(ValueError):
        await bind_roots(
            SimpleNamespace(project_manager=manager), tools, "work", None, "project"
        )
    tools.set_project_root.assert_not_called()
    tools.set_execution_root.assert_not_called()
