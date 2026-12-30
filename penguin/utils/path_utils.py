"""Resolve and enforce Penguin's project, workspace and active tool roots."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from penguin.config import WORKSPACE_PATH, get_project_config_paths, load_config

__all__ = [
    "ToolRoots",
    "enforce_allowed_path",
    "get_allowed_roots",
    "get_default_write_root",
    "is_path_allowed",
    "normalize_path",
    "resolve_tool_roots",
]


@dataclass(frozen=True, slots=True)
class ToolRoots:
    """Canonical startup selection shared by runtime, policy and file tools."""

    project: Path
    workspace: Path
    mode: str

    @property
    def active(self) -> Path:
        """Return the directory for relative operations."""
        return self.workspace if self.mode == "workspace" else self.project


def _section(config: object, key: str) -> Mapping[str, Any]:
    value = (
        config.get(key) if isinstance(config, Mapping) else getattr(config, key, None)
    )
    return value if isinstance(value, Mapping) else {}


def _mode(default: object) -> str:
    override = os.getenv("PENGUIN_WRITE_ROOT", "").strip().lower()
    if override in {"project", "workspace"}:
        return override
    return "workspace" if str(default).strip().lower() == "workspace" else "project"


def resolve_tool_roots(
    config: object | None = None,
    *,
    cwd_override: str | None = None,
) -> ToolRoots:
    """Select startup roots without changing the process or consulting a session.

    An explicit SDK workspace_path is already a resolved configuration choice.
    Raw YAML workspace.path remains subordinate to PENGUIN_WORKSPACE. A helper's
    explicit cwd_override is its own discovery anchor, as it was historically.
    """
    return _resolve_tool_roots(config, load_config(), cwd_override)


def _resolve_tool_roots(
    config: object | None, settings: Mapping[str, Any], cwd_override: str | None
) -> ToolRoots:
    override = os.getenv("PENGUIN_PROJECT_ROOT") if not cwd_override else None
    if override:
        project = Path(override).expanduser().resolve()
    else:
        start = Path(cwd_override or os.getenv("PENGUIN_CWD") or Path.cwd())
        start = start.expanduser().resolve()
        strategy = _section(config, "project").get(
            "root_strategy", _section(settings, "project").get("root_strategy")
        )
        project = (
            start
            if str(strategy).strip().lower() == "cwd"
            else get_project_config_paths(str(start))["project_root"]
        )

    explicit = (
        config.get("workspace_path")
        if isinstance(config, Mapping)
        else getattr(config, "workspace_path", None)
    )
    workspace = (
        explicit
        or os.getenv("PENGUIN_WORKSPACE")
        or _section(config, "workspace").get("path")
        or _section(settings, "workspace").get("path")
        or WORKSPACE_PATH
    )
    configured_mode = _section(config, "defaults").get(
        "write_root", _section(settings, "defaults").get("write_root")
    )
    return ToolRoots(
        project=project,
        workspace=Path(workspace).expanduser().resolve(),
        mode=_mode(configured_mode),
    )


def normalize_path(path: str) -> str:
    """Resolve a workspace-relative path, rejecting traversal and symlink escapes."""
    workspace = resolve_tool_roots().workspace
    relative = path.lstrip("/\\").removeprefix("workspace/")
    target = (workspace / relative).resolve()
    if not target.is_relative_to(workspace):
        raise ValueError("Attempted to access a file outside of the workspace.")
    return str(target)


def _additional_paths(entries: object) -> list[Path]:
    roots = []
    if isinstance(entries, list):
        for item in entries:
            if not isinstance(item, str) or not item.strip():
                continue
            try:
                roots.append(Path(item).expanduser().resolve())
            except (ValueError, OSError, RuntimeError):
                continue
    return roots


def get_allowed_roots(
    cwd_override: str | None = None,
) -> tuple[Path, Path, list[Path], list[Path]]:
    """Return project, workspace, additional project and additional context roots."""
    settings = load_config()
    roots = _resolve_tool_roots(None, settings, cwd_override)
    return (
        roots.project,
        roots.workspace,
        _additional_paths(_section(settings, "project").get("additional_directories")),
        _additional_paths(_section(settings, "context").get("additional_paths")),
    )


def _allowed_roots(root_pref: str, cwd_override: str | None) -> tuple[Path, ...]:
    from penguin.security.scoped_paths import execution_roots

    scoped = execution_roots()
    if scoped is not None:
        return scoped
    project, workspace, extra, context = get_allowed_roots(cwd_override)
    if root_pref == "project":
        return (project, *extra)
    if root_pref == "workspace":
        return (workspace, *context)
    if root_pref == "auto":
        return (project, workspace, *extra, *context)
    raise ValueError(f"Unknown file root mode: {root_pref!r}")


def is_path_allowed(
    target: Path, root_pref: str = "auto", cwd_override: str | None = None
) -> bool:
    """Check full path components under the selected or scoped roots."""
    try:
        resolved = target.expanduser().resolve()
        return any(
            resolved.is_relative_to(parent)
            for parent in _allowed_roots(root_pref, cwd_override)
        )
    except (ValueError, OSError, RuntimeError):
        return False


def get_default_write_root() -> str:
    """Select the active write mode using the same precedence as startup."""
    return _mode(_section(load_config(), "defaults").get("write_root"))


def enforce_allowed_path(
    target: Path, root_pref: str = "auto", cwd_override: str | None = None
) -> Path:
    """Return a resolved authorized target, or describe its effective boundaries."""
    from penguin.security.scoped_paths import enforce_execution_path
    from penguin.security.tool_approval import is_path_authorized

    resolved = enforce_execution_path(target)
    if is_path_authorized(resolved):
        return resolved
    roots = _allowed_roots(root_pref, cwd_override)
    if not any(resolved.is_relative_to(parent) for parent in roots):
        allowed = ", ".join(map(str, roots)) or "(none)"
        raise ValueError(
            f"Path not allowed by policy: {resolved}. "
            f"Allowed roots ({root_pref}): {allowed}"
        )
    return resolved
