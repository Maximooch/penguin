"""Structured file permissions are evaluated before any approval or read."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest

from penguin.config_schema import SecurityConfig
from penguin.security.permission_engine import (
    Operation,
    PermissionMode,
    PermissionResult,
)
from penguin.security.policies.workspace import WorkspaceBoundaryPolicy
from penguin.security.tool_approval import PreparedToolCall, ToolGrant
from penguin.security.tool_permissions import extract_resources_from_input
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in (
        "PENGUIN_YOLO",
        "PENGUIN_TOOL_ALLOWLIST_JSON",
        "PENGUIN_MCP_SERVERS_JSON",
    ):
        monkeypatch.delenv(key, raising=False)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(project))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    for name in (
        ".env",
        ".env.local",
        "private/data.py",
        "src/blocked.py",
        "src/credentials.py",
        "src/PRIVATE.KEY",
        ".ssh/identity",
        "keys/dev.pem",
    ):
        target = project / name
        target.parent.mkdir(exist_ok=True)
        target.write_text("value = 'blocked-contents'", encoding="utf-8")
    (project / ".env.example").write_text("NAME=", encoding="utf-8")
    (project / "src" / "visible.py").write_text("value = 'public'", encoding="utf-8")
    return project


@pytest.fixture
def manager(root: Path) -> Iterator[ToolManager]:
    config = {
        "security": {
            "allowed_paths": [str(root / "*")],
            "denied_paths": ["private", "src/blocked.py", "forbidden-alias"],
        }
    }
    tools = ToolManager(config, lambda *_: None, fast_startup=True)
    try:
        yield tools
    finally:
        tools.close_mcp()


def _denial(result: Any) -> None:
    payload = json.loads(result) if isinstance(result, str) else result
    assert payload["error"] == "permission_denied"
    assert "blocked-contents" not in str(payload)


@pytest.mark.parametrize("mode", list(PermissionMode))
@pytest.mark.parametrize(
    "target",
    [
        ".env",
        ".env.dev",
        "sub/.ENV.PRODUCTION",
        "nested/data.PEM",
        "sub/KEYS/private.key",
        "private/data.py",
        "src/blocked.py",
        "nested/team/credential-store",
        "sub/.aws/config",
        ".ssh/identity",
        "nested/.gnupg/gpg.conf",
        "nested/USER/PASSWORDS.TXT",
        "absolute/key.txt",
    ],
)
def test_denial_precedes_full_mode_and_operator_allowlist(
    root: Path, mode: PermissionMode, target: str
) -> None:
    policy = WorkspaceBoundaryPolicy(
        str(root),
        str(root),
        mode=mode,
        denied_paths=["private", r"SRC\blocked.py", str(root / "absolute")],
        allowed_paths=[str(root / "*")],
    )
    for operation in (
        Operation.FILESYSTEM_READ,
        Operation.FILESYSTEM_WRITE,
        Operation.FILESYSTEM_LIST,
    ):
        decision, _ = policy.check_operation(operation, str(root / target))
        assert decision == PermissionResult.DENY
        decision, _ = policy.check_operation(
            operation, target, {"permission_mode": "full_access"}
        )
        assert decision == PermissionResult.DENY


def test_default_template_and_unrelated_local_reads_survive(root: Path) -> None:
    policy = WorkspaceBoundaryPolicy(
        str(root), str(root), denied_paths=SecurityConfig().denied_paths
    )
    for target in (root / ".env.example", root.parent / "outside.txt"):
        assert (
            policy.check_operation(Operation.FILESYSTEM_READ, str(target))[0]
            == PermissionResult.ALLOW
        )
    policy.add_denied_path(".env.*")
    assert (
        policy.check_operation(Operation.FILESYSTEM_READ, str(root / ".env.example"))[0]
        == PermissionResult.DENY
    )


def test_expanded_home_and_request_directory_both_apply(
    root: Path, tmp_path: Path
) -> None:
    policy = WorkspaceBoundaryPolicy(
        str(root), str(root), denied_paths=["~/keys", "src/blocked.py"]
    )
    for target in (
        tmp_path / "keys" / "key.txt",
        root / "src" / "blocked.py",
        tmp_path / "another" / "src" / "blocked.py",
    ):
        result, _ = policy.check_operation(
            Operation.FILESYSTEM_READ,
            str(target),
            {"directory": str(tmp_path / "another")},
        )
        assert result == PermissionResult.DENY


@pytest.mark.parametrize(
    "tool", ["enhanced_read", "read_file", "write_to_file", "enhanced_write"]
)
def test_request_approval_and_aliases_never_suppress_a_hard_denial(
    manager: ToolManager, root: Path, tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatched = Mock(side_effect=AssertionError("protected path dispatched"))
    monkeypatch.setattr(manager, "_execute_file_operation", dispatched)
    result = manager.execute_tool(
        tool,
        {"path": "private/data.py", "content": "changed"},
        {"approval_policy": {"fileWrite": "allow", "permissionMode": "full_access"}},
    )
    _denial(result)
    dispatched.assert_not_called()
    assert "blocked-contents" in (root / "private/data.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["file1", "file2"])
async def test_diff_checks_both_targets_even_with_an_unrelated_path(
    manager: ToolManager, root: Path, field: str
) -> None:
    args = {
        "file1": "src/visible.py",
        "file2": "src/visible.py",
        field: ".env",
        "path": "src/visible.py",
    }
    _denial(await manager.execute_tool_async("enhanced_diff", args))
    targets = extract_resources_from_input(
        "enhanced_diff", args, {"directory": str(root)}
    )
    assert set(targets) == {str(root / ".env"), str(root / "src/visible.py")}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("grep_search", {"pattern": "value", "k": 20}),
        ("list_files", {"path": "src", "show_hidden": True}),
        ("find_file", {"filename": "*.py", "include_hidden": True}),
        ("get_file_map", {"directory": "src"}),
    ],
)
def test_discovered_paths_do_not_leak_protected_files(
    manager: ToolManager,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    result = str(manager.execute_tool(tool, arguments))
    assert "visible.py" in result
    for blocked in (
        "credentials.py",
        "blocked.py",
        "PRIVATE.KEY",
        "data.py",
        "blocked-contents",
    ):
        assert blocked not in result


def test_file_map_cannot_widen_the_selected_directory(
    manager: ToolManager, root: Path
) -> None:
    (root / "other.py").write_text("other", encoding="utf-8")
    result = manager.execute_tool("get_file_map", {"directory": str(root / "src")})
    assert "visible.py" in result
    assert "other.py" not in result
    _denial(manager.execute_tool("get_file_map", {"directory": "private"}))


def _directory_alias(alias: Path, target: Path) -> None:
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(alias))


def test_both_alias_and_destination_are_checked(
    manager: ToolManager, root: Path
) -> None:
    _directory_alias(root / "alias", root / "private")
    _directory_alias(root / "forbidden-alias", root / "src")
    for name in ("alias/data.py", "forbidden-alias/visible.py"):
        _denial(manager.execute_tool("read_file", {"path": name}))
    assert "public" in manager.execute_tool("read_file", {"path": "src/visible.py"})


def test_an_innocent_hard_link_name_cannot_hide_a_protected_file(
    manager: ToolManager, root: Path
) -> None:
    (root / "alias.txt").hardlink_to(root / ".env")
    _denial(manager.execute_tool("read_file", {"path": "alias.txt"}))
    assert "alias.txt" not in manager.execute_tool("list_files", {})


def test_approval_wait_rechecks_current_path_exclusions(
    manager: ToolManager, root: Path
) -> None:
    args = {"path": "src/visible.py"}
    call = prepare_tool_call(manager, "read_file", args, None)
    assert isinstance(call, PreparedToolCall)
    policy = WorkspaceBoundaryPolicy(
        str(root), str(root), require_approval=["filesystem.read"]
    )
    manager.permission_enforcer.add_policy(policy)
    assert manager.check_tool_permission("read_file", args)[0] == PermissionResult.ASK
    policy.add_denied_path("src/visible.py")
    with ToolGrant(manager, call, resumed=True).consume(manager) as outcome:
        _denial(outcome)
