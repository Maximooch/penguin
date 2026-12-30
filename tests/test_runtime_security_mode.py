"""A runtime security change reaches permission enforcement.

Covers SM-77: ``RuntimeConfig.set_security_mode`` and ``set_security_enabled``
notified the tool manager, which ignored both, so the API reported a new mode
or YOLO state while enforcement kept the one it was built with.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi import HTTPException

from penguin.config import RuntimeConfig, SecurityConfig
from penguin.security.permission_engine import PermissionResult
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    # These tests exercise writes under the workspace policy, including a
    # change of the active workspace while the manager is already running.
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "workspace")
    monkeypatch.setenv("PENGUIN_CWD", os.getcwd())
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", os.getcwd())
    monkeypatch.setenv("PENGUIN_WORKSPACE", os.environ["PENGUIN_WORKSPACE"])
    manager = ToolManager({}, lambda *_args: None, fast_startup=True)
    # A root change rescans the active root's file map; permissions ignore it.
    monkeypatch.setattr(manager, "_refresh_file_map", lambda: None)
    return manager


def _write(manager: ToolManager) -> PermissionResult | None:
    target = os.path.join(manager.workspace_root, "notes.txt")
    result, _reason = manager.check_tool_permission(
        "write_file", {"path": target, "content": "x"}
    )
    return result


def test_switching_to_read_only_denies_writes(manager: ToolManager) -> None:
    assert _write(manager) is PermissionResult.ALLOW

    manager.on_runtime_config_change("security_mode", "read_only")

    assert _write(manager) is PermissionResult.DENY


def test_the_workspace_boundary_follows_a_root_change(
    manager: ToolManager, tmp_path: Path
) -> None:
    target = {"path": str(tmp_path / "notes.txt"), "content": "x"}
    assert manager.check_tool_permission("write_file", target)[0] is not (
        PermissionResult.ALLOW
    )

    manager.on_runtime_config_change("workspace_root", str(tmp_path))

    assert manager.check_tool_permission("write_file", target)[0] is (
        PermissionResult.ALLOW
    )


def test_only_startup_environment_can_disable_checks(manager: ToolManager) -> None:
    manager.on_runtime_config_change("security_mode", "read_only")
    runtime = RuntimeConfig({"security": {"enabled": False}})
    assert runtime.security_enabled
    assert SecurityConfig.from_dict({"enabled": False}).enabled
    with pytest.raises(ValueError, match="PENGUIN_YOLO"):
        runtime.set_security_enabled(False)
    with pytest.raises(ValueError, match="PENGUIN_YOLO"):
        manager.on_runtime_config_change("security_enabled", False)
    assert runtime.security_enabled
    assert _write(manager) is PermissionResult.DENY


@pytest.mark.asyncio
async def test_api_cannot_disable_checks_or_partially_change_mode(
    manager: ToolManager,
) -> None:
    from penguin.web.routes import (
        SecurityConfigUpdate,
        get_security_config,
        toggle_yolo_mode,
        update_security_config,
    )

    runtime = RuntimeConfig({"security": {"enabled": False}})
    core = SimpleNamespace(runtime_config=runtime, tool_manager=manager)
    with pytest.raises(HTTPException) as exc:
        await update_security_config(
            SecurityConfigUpdate(mode="full", enabled=False), core
        )
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        await toggle_yolo_mode(True, core)
    assert exc.value.status_code == 400
    state = await get_security_config(core)
    assert state["enabled"] and not state["yolo_mode"]
    assert state["mode"] == "workspace"


@pytest.mark.asyncio
async def test_restoring_checks_overrides_yolo_on_lazy_enforcer_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.web.routes import get_security_config, toggle_yolo_mode

    monkeypatch.setenv("PENGUIN_YOLO", "true")
    config = {"security": {"mode": "read_only", "enabled": True}}
    manager = ToolManager(config, lambda *_args: None, fast_startup=True)
    runtime = RuntimeConfig(config)
    runtime.register_observer(manager.on_runtime_config_change)
    core = SimpleNamespace(runtime_config=runtime, tool_manager=manager)

    assert not SecurityConfig.from_dict(config["security"]).enabled
    assert (await get_security_config(core))["yolo_mode"]
    assert _write(manager) is None
    await toggle_yolo_mode(False, core)
    assert (await get_security_config(core))["enabled"]
    assert _write(manager) is PermissionResult.DENY
