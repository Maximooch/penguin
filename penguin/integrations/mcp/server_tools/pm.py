"""Project-management MCP server tools for Penguin."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from pydantic import StrictBool
from pydantic import ValidationError as InputError

from penguin.integrations.mcp.server_tools.base import MCPServerTool
from penguin.project.exceptions import TaskError, ValidationError
from penguin.project.models import TaskPhase, TaskStatus
from penguin.project.task_edits import TaskChanges, readiness
from penguin.web.services.project_payloads import (
    serialize_project_payload,
    serialize_task_payload,
)


def build_pm_tools(core: Any) -> list[MCPServerTool]:
    """Build default-on PM control-plane tools for a Penguin core-like object."""
    project_manager = getattr(core, "project_manager", None)
    if project_manager is None:
        return []

    def list_projects(arguments: dict[str, Any]) -> dict[str, Any]:
        status = _optional_str(arguments.get("status"))
        include_tasks = bool(arguments.get("include_tasks", False))
        projects = project_manager.list_projects(status=status)
        payloads = []
        for project in projects:
            tasks = (
                project_manager.list_tasks(project_id=project.id)
                if include_tasks
                else None
            )
            payloads.append(serialize_project_payload(project, tasks=tasks))
        return {"projects": payloads}

    def create_project(arguments: dict[str, Any]) -> dict[str, Any]:
        metadata = _metadata(arguments)
        project = project_manager.create_project(
            name=_required_str(arguments, "name"),
            description=_optional_str(arguments.get("description"))
            or f"Project: {_required_str(arguments, 'name')}",
            tags=_optional_str_list(arguments.get("tags")),
            budget_tokens=_optional_int(arguments.get("budget_tokens")),
            budget_minutes=_optional_int(arguments.get("budget_minutes")),
            workspace_path=_bounded_workspace_path(
                project_manager,
                arguments.get("workspace_path"),
            ),
            **metadata,
        )
        changed = False
        for attr in ("priority", "start_date", "due_date"):
            if attr in arguments and arguments[attr] is not None:
                setattr(project, attr, arguments[attr])
                changed = True
        if changed:
            project.updated_at = datetime.now(timezone.utc).isoformat()
            project_manager.storage.update_project(project)
        return {"project": serialize_project_payload(project)}

    def get_project(arguments: dict[str, Any]) -> dict[str, Any]:
        project_id = _required_str(arguments, "project_id")
        project = project_manager.get_project(project_id)
        if project is None:
            return {"error": "project_not_found", "project_id": project_id}
        tasks = (
            project_manager.list_tasks(project_id=project.id)
            if bool(arguments.get("include_tasks", True))
            else None
        )
        return {"project": serialize_project_payload(project, tasks=tasks)}

    def list_tasks(arguments: dict[str, Any]) -> dict[str, Any]:
        status = _parse_status(arguments.get("status"))
        phase = _optional_str(arguments.get("phase"))
        filter_by = _optional_str(arguments.get("readiness"))
        if filter_by and filter_by not in {"ready", "blocked", "not_ready"}:
            return {"error": "invalid_readiness"}
        if phase and phase not in {item.value for item in TaskPhase}:
            return {"error": "invalid_phase"}
        tasks = project_manager.list_tasks(
            project_id=_optional_str(arguments.get("project_id")),
            status=status,
            parent_task_id=_optional_str(arguments.get("parent_task_id")),
        )
        if phase:
            tasks = [task for task in tasks if task.phase.value == phase]
        if filter_by:
            occupied = project_manager.storage.one_shot_task_ids()
            tasks = [
                task
                for task in tasks
                if readiness(project_manager, task, occupied) == filter_by
            ]
        return {"tasks": [serialize_task_payload(task) for task in tasks]}

    def create_task(arguments: dict[str, Any]) -> dict[str, Any]:
        metadata = _metadata(arguments)
        task = project_manager.create_task(
            project_id=_optional_str(arguments.get("project_id")),
            title=_required_str(arguments, "title"),
            description=_optional_str(arguments.get("description"))
            or _required_str(arguments, "title"),
            parent_task_id=_optional_str(arguments.get("parent_task_id")),
            priority=_optional_int(arguments.get("priority"), default=1),
            tags=_optional_str_list(arguments.get("tags")),
            dependencies=_optional_str_list(arguments.get("dependencies")),
            due_date=_optional_str(arguments.get("due_date")),
            budget_tokens=_optional_int(arguments.get("budget_tokens")),
            budget_minutes=_optional_int(arguments.get("budget_minutes")),
            allowed_tools=_optional_str_list(arguments.get("allowed_tools")),
            acceptance_criteria=_optional_str_list(
                arguments.get("acceptance_criteria")
            ),
            definition_of_done=_optional_str(arguments.get("definition_of_done")),
            blueprint_id=_optional_str(arguments.get("blueprint_id")),
            blueprint_source=_optional_str(arguments.get("blueprint_source")),
            recipe=_optional_str(arguments.get("recipe")),
            **metadata,
        )
        return {"task": serialize_task_payload(task)}

    def get_task(arguments: dict[str, Any]) -> dict[str, Any]:
        task_id = _required_str(arguments, "task_id")
        task = project_manager.get_task(task_id)
        if task is None:
            return {"error": "task_not_found", "task_id": task_id}
        return {"task": serialize_task_payload(task)}

    def update_task(arguments: dict[str, Any]) -> dict[str, Any]:
        task_id = _required_str(arguments, "task_id")
        task = project_manager.get_task(task_id)
        project = _optional_str(arguments.get("project_id"))
        if task is None or (project and project != task.project_id):
            return {"error": "task_not_found", "task_id": task_id}
        dry_run = arguments.get("dry_run")
        dry_run = True if dry_run is None else dry_run
        expected = arguments.get("expected_updated_at")
        if dry_run is True and expected is None:
            expected = task.updated_at
        changes = arguments.get("changes")
        if isinstance(changes, TaskChanges):
            changes = changes.model_dump(exclude_unset=True, mode="json")
        try:
            updated = project_manager.edit_task(
                task_id,
                changes,
                dry_run=dry_run,
                expected_updated_at=expected,
            )
        except InputError as exc:
            return {
                "error": "invalid_task_update",
                "reason": exc.errors(include_input=False)[0]["msg"],
            }
        except (TaskError, ValidationError) as exc:
            return {"error": "task_update_rejected", "reason": str(exc)}
        return {
            "status": "dry_run" if dry_run else "applied",
            "expected_updated_at": task.updated_at if dry_run else updated.updated_at,
            "task": serialize_task_payload(updated),
        }

    changes_schema = TaskChanges.model_json_schema()
    definitions = changes_schema.pop("$defs", {})
    edit_schema = _schema(
        {
            "task_id": {"type": "string"},
            "project_id": {"type": "string"},
            "changes": changes_schema,
            "expected_updated_at": {
                "type": "string", "description": "Required to apply a preview."
            },
            "dry_run": {"type": "boolean", "default": True},
        },
        required=["task_id", "changes"],
    )
    edit_schema["$defs"] = definitions

    return [
        MCPServerTool(
            name="penguin_pm_list_projects",
            description="List Penguin projects, optionally including their tasks.",
            input_schema=_schema(
                {
                    "status": {"type": "string"},
                    "include_tasks": {"type": "boolean"},
                }
            ),
            handler=list_projects,
        ),
        MCPServerTool(
            name="penguin_pm_create_project",
            description="Create a Penguin project with rich PM metadata.",
            input_schema=_schema(
                {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "workspace_path": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "priority": {"type": "integer"},
                    "budget_tokens": {"type": "integer"},
                    "budget_minutes": {"type": "integer"},
                    "start_date": {"type": "string"},
                    "due_date": {"type": "string"},
                    "metadata": {"type": "object"},
                },
                required=["name"],
            ),
            handler=create_project,
        ),
        MCPServerTool(
            name="penguin_pm_get_project",
            description="Get one Penguin project by ID, including tasks by default.",
            input_schema=_schema(
                {
                    "project_id": {"type": "string"},
                    "include_tasks": {"type": "boolean"},
                },
                required=["project_id"],
            ),
            handler=get_project,
        ),
        MCPServerTool(
            name="penguin_pm_list_tasks",
            description="Filter tasks by project, status, parent, phase or readiness.",
            input_schema=_schema(
                {
                    "project_id": {"type": "string"},
                    "status": {"type": "string"},
                    "parent_task_id": {"type": "string"},
                    "phase": {
                        "type": "string",
                        "enum": [item.value for item in TaskPhase],
                    },
                    "readiness": {
                        "type": "string",
                        "enum": ["ready", "blocked", "not_ready"],
                    },
                }
            ),
            handler=list_tasks,
        ),
        MCPServerTool(
            name="penguin_pm_create_task",
            description="Create a rich Penguin PM task without starting execution.",
            input_schema=_schema(
                {
                    "project_id": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "parent_task_id": {"type": "string"},
                    "priority": {"type": "integer"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "dependencies": {"type": "array", "items": {"type": "string"}},
                    "due_date": {"type": "string"},
                    "budget_tokens": {"type": "integer"},
                    "budget_minutes": {"type": "integer"},
                    "allowed_tools": {"type": "array", "items": {"type": "string"}},
                    "acceptance_criteria": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "definition_of_done": {"type": "string"},
                    "blueprint_id": {"type": "string"},
                    "blueprint_source": {"type": "string"},
                    "recipe": {"type": "string"},
                    "metadata": {"type": "object"},
                },
                required=["title"],
            ),
            handler=create_task,
        ),
        MCPServerTool(
            name="penguin_pm_update_task",
            description=(
                "Preview a task update. Apply with dry_run=false and the reviewed "
                "expected_updated_at. Cannot claim, execute or approve a task."
            ),
            input_schema=edit_schema,
            argument_types={"changes": TaskChanges, "dry_run": StrictBool},
            handler=update_task,
        ),
        MCPServerTool(
            name="penguin_pm_get_task",
            description="Get one Penguin PM task by ID with lifecycle truth.",
            input_schema=_schema(
                {"task_id": {"type": "string"}},
                required=["task_id"],
            ),
            handler=get_task,
        ),
    ]


def _schema(
    properties: dict[str, dict[str, Any]], *, required: Optional[list[str]] = None
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _metadata(arguments: dict[str, Any]) -> dict[str, Any]:
    value = arguments.get("metadata")
    return dict(value) if isinstance(value, dict) else {}


def _required_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is required")
    return value.strip()


def _optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return str(value)


def _bounded_workspace_path(project_manager: Any, value: Any) -> Optional[Path]:
    """Return a workspace path bounded to ProjectManager.workspace_path."""
    if value in (None, ""):
        return None
    root = Path(project_manager.workspace_path).expanduser().resolve()
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if path != root and root not in path.parents:
        raise PermissionError(
            f"workspace_path must be inside Penguin workspace: {root}"
        )
    return path


def _optional_path(value: Any) -> Optional[Path]:
    text = _optional_str(value)
    return Path(text).expanduser().resolve() if text else None


def _optional_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None:
        return default
    return int(value)


def _optional_str_list(value: Any) -> Optional[list[str]]:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    return None


def _parse_status(value: Any) -> Optional[TaskStatus]:
    text = _optional_str(value)
    if text is None:
        return None
    try:
        return TaskStatus(text.lower())
    except ValueError as exc:
        valid = ", ".join(status.value for status in TaskStatus)
        raise ValueError(
            f"invalid status {text!r}, valid statuses are: {valid}"
        ) from exc


__all__ = ["build_pm_tools"]
