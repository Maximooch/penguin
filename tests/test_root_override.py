"""Root selection, runtime changes and permission boundaries at real dispatch."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.config import RuntimeConfig
from penguin.security.permission_engine import PermissionResult
from penguin.security.policies.workspace import WorkspaceBoundaryPolicy
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.tool_manager import ToolManager
from penguin.utils import path_utils

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    paths = {
        "project": tmp_path / "repo",
        "cwd": tmp_path / "repo" / "nested",
        "override": tmp_path / "override",
        "workspace": tmp_path / "workspace",
        "sdk": tmp_path / "sdk",
        "other": tmp_path / "repo-backup",
    }
    for path in paths.values():
        path.mkdir(parents=True)
    (paths["project"] / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENGUIN_CWD", str(paths["cwd"]))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(paths["workspace"]))
    for key in ("PENGUIN_PROJECT_ROOT", "PENGUIN_WRITE_ROOT", "PENGUIN_YOLO"):
        monkeypatch.setenv(key, "")
    monkeypatch.setattr(path_utils, "load_config", lambda: {})
    return {key: path.resolve() for key, path in paths.items()}


def _manager(config: Any = None) -> ToolManager:
    return ToolManager(config or {}, lambda *_args: None, fast_startup=True)


@pytest.mark.parametrize(
    "project_env,strategy,env_mode,default,expected_project,expected_mode",
    [
        ("", "git-root", "", "", "project", "project"),
        ("", "cwd", "", "workspace", "cwd", "workspace"),
        ("", "cwd", "invalid", "workspace", "cwd", "workspace"),
        ("", "git-root", "workspace", "project", "project", "workspace"),
        ("override", "cwd", "PROJECT", "workspace", "override", "project"),
        ("override", "git-root", "workspace", "bad", "override", "workspace"),
    ],
)
def test_runtime_dispatch_and_guarded_writes_agree(
    roots: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    project_env: str,
    strategy: str,
    env_mode: str,
    default: str,
    expected_project: str,
    expected_mode: str,
) -> None:
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", project_env)
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", env_mode)
    cfg = {
        "project": {"root_strategy": strategy},
        "workspace": {"path": str(roots["other"])},
        "defaults": {"write_root": default},
    }
    monkeypatch.setattr(path_utils, "load_config", lambda: cfg)
    manager = _manager(cfg)
    runtime = RuntimeConfig(cfg)
    project, workspace, *_ = path_utils.get_allowed_roots()
    policy = WorkspaceBoundaryPolicy().to_dict()
    assert project == roots[expected_project]
    assert workspace == roots["workspace"]
    assert (
        runtime.project_root
        == manager.project_root
        == policy["project_root"]
        == str(project)
    )
    assert (
        runtime.workspace_root
        == manager.workspace_root
        == policy["workspace_root"]
        == str(workspace)
    )
    assert (
        runtime.execution_mode
        == manager.file_root_mode
        == path_utils.get_default_write_root()
        == expected_mode
    )
    active = workspace if expected_mode == "workspace" else project
    inactive = project if expected_mode == "workspace" else workspace
    assert runtime.active_root == manager._resolve_file_root() == str(active)
    args = {"path": "sub/file.txt", "content": "right root"}
    assert (
        manager.check_tool_permission("create_file", args)[0] == PermissionResult.ALLOW
    )
    result = manager.execute_tool("create_file", args)
    assert "created successfully" in str(result)
    assert (active / "sub/file.txt").read_text(encoding="utf-8") == "right root"
    assert not (inactive / "sub/file.txt").exists()
    assert "right root" in str(
        manager.execute_tool("read_file", {"path": "sub/file.txt"})
    )
    assert path_utils.is_path_allowed(active / "file.txt", expected_mode)
    assert not path_utils.is_path_allowed(inactive / "file.txt", expected_mode)
    absolute = {"path": str(inactive / "file.txt"), "content": "x"}
    assert (
        manager.check_tool_permission("create_file", absolute)[0]
        == PermissionResult.ASK
    )
    paired = {
        "directory": str(active),
        "project_root": str(project),
        "workspace_root": str(workspace),
    }
    assert (
        manager.check_tool_permission("create_file", absolute, paired)[0]
        == PermissionResult.ALLOW
    )


def test_workspace_startup_preserves_discovered_project_before_switching_cwd(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(roots["cwd"])
    monkeypatch.delenv("PENGUIN_CWD")
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "workspace")
    runtime = RuntimeConfig()
    assert runtime.active_root == str(roots["workspace"])
    assert path_utils.get_allowed_roots()[:2] == (roots["project"], roots["workspace"])
    manager = _manager()
    assert manager.project_root == str(roots["project"])
    assert manager.workspace_root == str(roots["workspace"])


@pytest.mark.parametrize("typed", [False, True])
def test_sdk_workspace_precedes_ambient_workspace_and_is_normalized(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, typed: bool
) -> None:
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "workspace")
    config = {"workspace_path": "override/../sdk"}
    manager = _manager(SimpleNamespace(**config) if typed else config)
    assert RuntimeConfig(config).active_root == manager._file_root == str(roots["sdk"])
    result = manager.execute_tool("create_file", {"path": "sdk.txt", "content": "ok"})
    assert "created successfully" in str(result)
    assert (roots["sdk"] / "sdk.txt").is_file()
    assert not (roots["workspace"] / "sdk.txt").exists()


def test_boundaries_compare_path_components_and_diagnose_rejected_root(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling = roots["other"] / "file.txt"
    assert not path_utils.is_path_allowed(sibling, "project")
    assert not path_utils.is_path_allowed(roots["project"], "typo")
    assert path_utils.is_path_allowed(roots["project"] / "inside")
    with pytest.raises(ValueError) as denied:
        path_utils.enforce_allowed_path(sibling, "project")
    assert str(roots["project"]) in str(denied.value)
    assert "project" in str(denied.value)
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(roots["project"]))
    with pytest.raises(ValueError, match="outside"):
        path_utils.normalize_path("../repo-backup/file.txt")
    assert path_utils.normalize_path("workspace/nested/file.txt") == str(
        roots["cwd"] / "file.txt"
    )


def _link_directory(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


def test_symlink_escape_is_not_part_of_the_project(roots: dict[str, Path]) -> None:
    link = roots["project"] / "link"
    _link_directory(link, roots["other"])
    assert not path_utils.is_path_allowed(link / "outside")


def test_active_root_replaced_by_a_link_cannot_redirect_writes(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = roots["override"]
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(original))
    manager = _manager()
    original.rmdir()
    _link_directory(original, roots["other"])
    result = manager.execute_tool("create_file", {"path": "unwanted.txt"})
    assert json.loads(str(result))["error"] == "permission_denied"
    assert not (roots["other"] / "unwanted.txt").exists()


def test_runtime_change_rebinds_policy_and_guarded_helpers(
    roots: dict[str, Path],
) -> None:
    manager = _manager()
    runtime = RuntimeConfig()
    runtime.register_observer(manager.on_runtime_config_change)
    old_policy = manager.permission_enforcer
    runtime.set_execution_mode("workspace")
    runtime.set_project_root(roots["override"])
    runtime.set_workspace_root(roots["sdk"])
    assert manager.permission_enforcer is not old_policy
    assert manager._file_root == runtime.active_root == str(roots["sdk"])
    assert path_utils.get_allowed_roots()[:2] == (roots["override"], roots["sdk"])
    assert path_utils.is_path_allowed(roots["override"] / "new", "project")
    assert not path_utils.is_path_allowed(roots["project"] / "old", "project")


@pytest.mark.asyncio
async def test_live_request_wins_over_nested_context_without_changing_process(
    roots: dict[str, Path],
) -> None:
    manager = _manager()
    original = os.environ["PENGUIN_CWD"]

    async def write(target: Path) -> None:
        with execution_context_scope(ExecutionContext(directory=str(target))):
            forged = {
                "directory": str(roots["other"]),
                "workspace_root": str(roots["other"]),
            }
            result = await manager.execute_tool_async(
                "create_file", {"path": "result.txt", "content": target.name}, forged
            )
            assert "created successfully" in str(result)
            decision, reason = manager.check_tool_permission(
                "create_file", {"path": str(roots["other"] / "escape.txt")}
            )
            assert decision == PermissionResult.ASK
            assert str(target) in reason

    await asyncio.gather(write(roots["sdk"]), write(roots["override"]))
    assert os.environ["PENGUIN_CWD"] == original
    for name in ("sdk", "override"):
        assert (roots[name] / "result.txt").read_text(encoding="utf-8") == name
    assert not (roots["other"] / "result.txt").exists()


@pytest.mark.parametrize("invalid", ["missing", "file", "outside"])
def test_invalid_request_root_never_falls_back_to_parent(
    roots: dict[str, Path], invalid: str
) -> None:
    manager = _manager()
    directory = roots["other"] / invalid
    if invalid == "file":
        directory.write_text("data", encoding="utf-8")
    elif invalid == "outside":
        directory = roots["other"]
    with execution_context_scope(
        ExecutionContext(
            directory=str(directory),
            allowed_roots=(str(roots["project"]),) if invalid == "outside" else None,
        )
    ):
        result = manager.execute_tool("create_file", {"path": "unwanted.txt"})
    payload = json.loads(str(result))
    assert payload["error"] == "permission_denied"
    assert str(directory) in payload["reason"]
    assert not (roots["other"] / "unwanted.txt").exists()
    assert not (roots["project"] / "unwanted.txt").exists()
