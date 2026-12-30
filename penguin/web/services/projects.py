from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException

from penguin.core import PenguinCore
from penguin.project.blueprint_parser import (
    BlueprintDiagnostic,
    BlueprintDiagnosticsReport,
    BlueprintParseError,
    BlueprintParser,
)
from penguin.project.exceptions import ValidationError
from penguin.project.models import Project
from penguin.web.schemas.projects import ProjectCreateRequest
from penguin.web.services.http_errors import operation
from penguin.web.services.project_execution import (
    run_project_workflow,
    start_project_execution,
)
from penguin.web.services.project_payloads import serialize_task_payload

__all__ = [
    "create_project",
    "delete_project_with_tasks",
    "get_project",
    "initialize_project_from_blueprint",
    "list_projects",
    "run_project_workflow",
    "start_project_execution",
]


def _summary(project: Project, *, created: bool = False) -> dict[str, Any]:
    payload = {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "status": project.status,
        "workspace_path": project.workspace_path,
        "created_at": project.created_at or None,
    }
    if not created:
        payload["updated_at"] = project.updated_at or None
    return payload


async def create_project(
    core: PenguinCore, request: ProjectCreateRequest
) -> dict[str, Any]:
    """Persist a project and return the original creation payload."""
    with operation("Project creation"):
        project = await core.project_manager.create_project_async(
            name=request.name,
            description=request.description or f"Project: {request.name}",
            workspace_path=request.workspace_path,
        )
        return _summary(project, created=True)


async def list_projects(core: PenguinCore) -> dict[str, Any]:
    """Return project summaries without a separate task lookup for each one."""
    with operation("Project listing"):
        projects = await core.project_manager.list_projects_async()
        return {"projects": [_summary(project) for project in projects]}


async def get_project(core: PenguinCore, project_id: str) -> dict[str, Any]:
    """Resolve one project and include only its public task snapshots."""
    with operation("Project lookup"):
        project = await core.project_manager.get_project_async(project_id)
        if not project:
            raise HTTPException(404, detail=f"Project {project_id} not found")
        tasks = await core.project_manager.list_tasks_async(project_id=project_id)
        return {
            **_summary(project),
            "tasks": [serialize_task_payload(task) for task in tasks],
        }


def _delete_project_and_tasks(core: PenguinCore, project_id: str) -> None:
    """Delete a project and its tasks for bootstrap rollback paths."""
    tasks = core.project_manager.list_tasks(project_id=project_id)
    for task in tasks:
        core.project_manager.storage.delete_task(task.id)
    core.project_manager.storage.delete_project(project_id)


def _serialize_diagnostic(diagnostic: BlueprintDiagnostic) -> Dict[str, Any]:
    """Return a JSON-safe diagnostic payload."""
    if hasattr(diagnostic, "to_dict"):
        return diagnostic.to_dict()
    return dict(diagnostic.__dict__)


def _bootstrap_failure_detail(
    message: str,
    diagnostics: Optional[BlueprintDiagnosticsReport] = None,
) -> Dict[str, Any]:
    """Build a consistent rollback response payload."""
    detail: Dict[str, Any] = {"message": message}
    if diagnostics is not None:
        detail["diagnostics"] = [
            _serialize_diagnostic(diagnostic)
            for diagnostic in diagnostics.diagnostics
        ]
    return detail


def _build_empty_blueprint_report(source: str) -> BlueprintDiagnosticsReport:
    """Return an error report for effectively empty Blueprint imports."""
    return BlueprintDiagnosticsReport(
        diagnostics=[
            BlueprintDiagnostic(
                code="BP-LINT-004",
                severity="error",
                message="Blueprint does not define any importable tasks.",
                source=source,
                suggestion="Add at least one task under the Tasks section before initializing a project.",
            )
        ]
    )


async def initialize_project_from_blueprint(
    *,
    core: PenguinCore,
    name: str,
    description: Optional[str],
    workspace_path: Optional[str],
    blueprint_path: Optional[str],
) -> Dict[str, Any]:
    """Create a project and optionally parse/lint/sync a Blueprint into it."""
    try:
        project = await core.project_manager.create_project_async(
            name=name,
            description=description or f"Project: {name}",
            workspace_path=Path(workspace_path).expanduser().resolve() if workspace_path else None,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    response: Dict[str, Any] = {
        "project": {
            "id": project.id,
            "name": project.name,
            "description": project.description,
            "status": project.status,
            "workspace_path": project.workspace_path,
            "created_at": project.created_at,
        }
    }

    if not blueprint_path:
        return response

    blueprint_file = Path(blueprint_path).expanduser().resolve()

    try:
        parser = BlueprintParser(base_path=blueprint_file.parent)
        blueprint = parser.parse_file(blueprint_file)
        diagnostics = parser.lint_blueprint(blueprint, source=str(blueprint_file))
        if diagnostics.has_errors:
            _delete_project_and_tasks(core, project.id)
            raise HTTPException(
                status_code=400,
                detail=_bootstrap_failure_detail(
                    "Blueprint validation failed. Project initialization rolled back.",
                    diagnostics,
                ),
            )

        if not blueprint.items:
            empty_report = _build_empty_blueprint_report(str(blueprint_file))
            _delete_project_and_tasks(core, project.id)
            raise HTTPException(
                status_code=400,
                detail=_bootstrap_failure_detail(
                    "Blueprint import produced no tasks. Project initialization rolled back.",
                    empty_report,
                ),
            )

        sync_result = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: core.project_manager.sync_blueprint(
                blueprint,
                project_id=project.id,
                create_missing=True,
                update_existing=True,
            ),
        )
        ready_tasks = await core.project_manager.get_ready_tasks_async(project.id)
        response["blueprint"] = {
            "path": str(blueprint_file),
            "tasks_created": len(sync_result.get("created", [])),
            "tasks_updated": len(sync_result.get("updated", [])),
            "tasks_skipped": len(sync_result.get("skipped", [])),
            "ready_tasks": len(ready_tasks),
            "warnings": [
                _serialize_diagnostic(diagnostic)
                for diagnostic in diagnostics.diagnostics
                if getattr(diagnostic, "severity", None) == "warning"
            ],
        }
        return response
    except BlueprintParseError as exc:
        _delete_project_and_tasks(core, project.id)
        raise HTTPException(
            status_code=400,
            detail=_bootstrap_failure_detail(
                f"Blueprint parse failed: {exc}",
            ),
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        _delete_project_and_tasks(core, project.id)
        raise HTTPException(status_code=500, detail=f"Error initializing project: {exc}") from exc


async def delete_project_with_tasks(*, core: PenguinCore, project_id: str) -> Dict[str, Any]:
    """Delete a project and its tasks, returning a truthful summary."""
    project = await core.project_manager.get_project_async(project_id)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")

    tasks = await core.project_manager.list_tasks_async(project_id=project.id)
    _delete_project_and_tasks(core, project.id)

    return {
        "project": {
            "id": project.id,
            "name": project.name,
            "description": project.description,
            "status": project.status,
        },
        "deleted_tasks": len(tasks),
        "message": f"Project '{project.name}' deleted successfully.",
    }
