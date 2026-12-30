"""HTTP adapters for project commands and inspection."""

from typing import Any

from fastapi import APIRouter, Depends

from penguin.core import PenguinCore
from penguin.web.dependencies import get_core
from penguin.web.schemas.projects import (
    ProjectCreateRequest,
    ProjectInitRequest,
    ProjectRunRequest,
    ProjectStartRequest,
)
from penguin.web.services import projects

__all__ = [
    "create_project",
    "delete_project",
    "get_project",
    "init_project",
    "list_projects",
    "router",
    "run_project",
    "start_project",
]

router = APIRouter()


@router.post("/api/v1/projects", response_model=None)
async def create_project(
    request: ProjectCreateRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Create a new project."""
    return await projects.create_project(core, request)


@router.get("/api/v1/projects", response_model=None)
async def list_projects(core: PenguinCore = Depends(get_core)) -> dict[str, Any]:
    """List all projects."""
    return await projects.list_projects(core)


@router.post("/api/v1/projects/init", response_model=None)
async def init_project(
    request: ProjectInitRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Initialize a project and optionally sync a Blueprint into it."""
    return await projects.initialize_project_from_blueprint(
        core=core,
        name=request.name,
        description=request.description,
        workspace_path=request.workspace_path,
        blueprint_path=request.blueprint_path,
    )


@router.post("/api/v1/projects/start", response_model=None)
async def start_project(
    request: ProjectStartRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Start project execution through the real RunMode path."""
    return await projects.start_project_execution(
        core=core,
        project_identifier=request.project_identifier,
        continuous=request.continuous,
        time_limit=request.time_limit,
        session_id=request.session_id,
        directory=request.directory,
    )


@router.post("/api/v1/projects/run", response_model=None)
async def run_project(
    request: ProjectRunRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Parse a project spec and immediately start the resulting project workflow."""
    return await projects.run_project_workflow(
        core=core,
        spec_path=request.spec_path,
        markdown_content=request.markdown_content,
        continuous=request.continuous,
        time_limit=request.time_limit,
        session_id=request.session_id,
        directory=request.directory,
    )


@router.get("/api/v1/projects/{project_id}", response_model=None)
async def get_project(
    project_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Get a specific project by ID."""
    return await projects.get_project(core, project_id)


@router.delete("/api/v1/projects/{project_id}", response_model=None)
async def delete_project(
    project_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Delete a project and its tasks."""
    return await projects.delete_project_with_tasks(core=core, project_id=project_id)
