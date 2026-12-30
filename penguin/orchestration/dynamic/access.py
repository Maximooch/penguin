"""Trusted operator configuration and the current local audit scope."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError

from penguin.config import get_user_config_path
from penguin.core_runtime.session_lookup import session_file_exists
from penguin.security.agent_registry import agent_registry_for
from penguin.security.scoped_paths import persisted_roots
from penguin.system.execution_context import get_current_execution_context

from .schema import DynamicLimits, WorkflowError
from .worker import AuditScope

if TYPE_CHECKING:
    from .schema import AuditRequest

__all__ = ["WorkflowUnavailable", "load_limits", "resolve_scope"]


class WorkflowUnavailable(WorkflowError):
    """Operator policy does not enable dynamic workflows in this runtime."""


def load_limits() -> DynamicLimits:
    """Only the user configuration can enable audits or change operator caps."""
    location = get_user_config_path()
    try:
        with location.open("rb") as source:
            raw = source.read(1_048_577)
        if len(raw) > 1_048_576:
            raise WorkflowUnavailable("User configuration exceeds the size limit")
        document = yaml.safe_load(raw)
        block = (document or {}).get("orchestration", {}).get("dynamic_workflows", {})
        return DynamicLimits.model_validate(block, strict=True)
    except FileNotFoundError:
        return DynamicLimits()
    except (
        AttributeError,
        OSError,
        RecursionError,
        UnicodeError,
        ValidationError,
        yaml.YAMLError,
    ) as error:
        raise WorkflowUnavailable("Invalid user workflow settings") from error


def _root(core: Any, request: AuditRequest) -> Path:
    projects = core.project_manager
    project = projects.get_project(request.project_id)
    if not project or project.status != "active" or not project.workspace_path:
        raise WorkflowError("An active local project is required")
    if request.task_id:
        task = projects.get_task(request.task_id)
        if not task or task.project_id != project.id:
            raise WorkflowError("Task does not belong to the selected project")
    root = Path(project.workspace_path).resolve(strict=True)
    workspace = Path(projects.workspace_path).resolve(strict=True)
    if (
        not root.is_dir()
        or workspace.is_relative_to(root)
        or get_user_config_path().resolve().is_relative_to(root)
    ):
        raise WorkflowError("Audit root must exclude Penguin's private storage")
    return root


def _session(core: Any, request: AuditRequest, root: Path) -> None:
    manager = core.conversation_manager
    session_id = request.source_session_id
    parent = manager.agent_sessions["default"].session
    store = manager.agent_session_managers["default"]
    if parent.id != session_id or not session_file_exists(store, session_id):
        raise WorkflowError("Select the original local source session")
    persisted = store.read_session(session_id, refresh=True).session
    if not persisted or persisted.id != session_id:
        raise WorkflowError("Source session is unavailable")
    mapping = getattr(core, "_opencode_session_directories", {})
    bound = mapping.get(session_id) if isinstance(mapping, dict) else None
    directories = [bound] if bound else []
    for item in (parent, persisted):
        metadata = item.metadata
        if (
            metadata.get("agent_id", "default") != "default"
            or metadata.get("parentID")
            or metadata.get("parent_agent_id")
            or metadata.get("archived")
            or metadata.get("deleted")
        ):
            raise WorkflowError("A live primary session is required")
        if metadata.get("directory"):
            directories.append(metadata["directory"])
        roots = persisted_roots(metadata.get("execution_allowed_roots"))
        if roots is not None and not any(root.is_relative_to(path) for path in roots):
            raise WorkflowError("Project is outside the source session roots")
    if not directories or any(
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or Path(path).resolve(strict=True) != root
        for path in directories
    ):
        raise WorkflowError("Project and source session directories must match")


def resolve_scope(core: Any, request: AuditRequest) -> AuditScope:
    """Check before planning, approval, resumption and each child release."""
    try:
        root = _root(core, request)
        _session(core, request, root)
        caller = get_current_execution_context()
        if caller and (
            caller.agent_id not in (None, "default")
            or caller.approval_policy is not None
            or (
                caller.allowed_roots is not None
                and not any(root.is_relative_to(path) for path in caller.allowed_roots)
            )
        ):
            raise WorkflowError("This caller cannot start a local audit")
        registry = agent_registry_for(core)
        if (
            registry is None
            or registry.get("default") is None
            or core.tool_manager._permission_enabled is not True
        ):
            raise WorkflowUnavailable("Workflow permission checks are unavailable")
        tools = core.tool_manager.effective_tool_policy({"agent_id": "default"})
        allowed = tools.allowed_names
        permissions = registry.snapshot_permissions("default")
        for key in ("operations", "require_approval"):
            if key in permissions:
                permissions[key] = sorted(permissions[key])
        policy = {
            "permissions": permissions,
            "tools": sorted(allowed) if allowed is not None else None,
        }
        model = core.api_client.model_config
        if not all(
            isinstance(value, str) and value.strip()
            for value in (model.provider, model.model, model.client_preference)
        ):
            raise WorkflowError("The selected model is unavailable")
        return AuditScope.resolve(root, model, policy)
    except WorkflowError:
        raise
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        raise WorkflowError("Local workflow scope is unavailable") from error
