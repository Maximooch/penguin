"""Choose CLI paths before creating services and bind the same roots afterwards."""

from __future__ import annotations

import asyncio
import importlib
import os
from pathlib import Path
from typing import Any

__all__ = ["bind_roots", "configure_roots", "set_workspace"]


def set_workspace(path: str | Path) -> Path:
    """Publish one normalized workspace without changing the process directory."""
    resolved = Path(path).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError("The workspace must be a directory.")
    config_module = importlib.import_module("penguin.config")
    config_module.WORKSPACE_PATH = resolved
    os.environ["PENGUIN_WORKSPACE"] = str(resolved)
    return resolved


def _existing_project(workspace: Path, project: str) -> Path | None:
    """Prefer an explicitly named directory over a workspace project alias."""
    candidate = Path(project).expanduser()
    if candidate.is_dir():
        return candidate.resolve()
    if candidate.exists():
        raise ValueError("The selected project is not a directory.")
    if candidate.is_absolute() or len(candidate.parts) != 1:
        raise ValueError("The selected project directory does not exist.")
    projects = workspace / "projects"
    alias = projects / candidate
    if alias.is_dir():
        selected = alias.resolve()
        if not selected.is_relative_to(projects.resolve()):
            raise ValueError("The workspace project alias points outside projects.")
        return selected
    return None


def configure_roots(
    workspace: str | Path,
    project: str | None,
    root: str | None,
) -> tuple[Path | None, Path]:
    """Resolve relative paths from the shell. Clear stale hints on each call."""
    mode = (root or "project").lower()
    if mode not in ("project", "workspace"):
        raise ValueError("Choose 'project' or 'workspace' for --root.")
    path = Path(workspace).expanduser().resolve()
    selected = _existing_project(path, project) if project else None
    active = path if mode == "workspace" else selected or Path.cwd().resolve()
    set_workspace(path)
    if selected is not None:
        os.environ["PENGUIN_PROJECT_ROOT"] = str(selected)
    else:
        os.environ.pop("PENGUIN_PROJECT_ROOT", None)
    os.environ["PENGUIN_CWD"] = str(active)
    os.environ["PENGUIN_WRITE_ROOT"] = mode
    return selected, path


async def _stored_directory(manager: Any, project: str) -> Path:
    """Resolve a stored ID or one exact name before a write can be dispatched."""
    if manager is None:
        raise ValueError("Project lookup is unavailable.")
    match = await manager.get_project_async(project)
    if match is None:
        items = await manager.list_projects_async()
        matches = [item for item in items if item.name == project]
        if len(matches) > 1:
            raise ValueError("Ambiguous project name. Use its project ID.")
        match = matches[0] if matches else None
    location = getattr(match, "workspace_path", None)
    if not location:
        raise ValueError("The project has no accessible workspace. Use a directory.")
    directory = Path(location).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError("The saved project directory is unavailable.")
    return directory


async def bind_roots(
    core: Any, tools: Any, project: str | None, directory: Path | None, root: str | None
) -> None:
    """Bind selected roots or fail before running against a fallback directory."""
    if project:
        selected = directory or await _stored_directory(
            getattr(core, "project_manager", None), project
        )
        await asyncio.to_thread(tools.set_project_root, selected)
    if root:
        mode = root.lower()
        if mode not in {"project", "workspace"}:
            raise ValueError("Invalid execution root.")
        await asyncio.to_thread(tools.set_execution_root, mode)
