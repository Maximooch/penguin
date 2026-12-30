"""Discovery and session activation of existing skills."""

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from penguin.core import PenguinCore
from penguin.web.dependencies import get_core
from penguin.web.services import skills

__all__ = [
    "SkillActivateRequest",
    "SkillDeactivateRequest",
    "activate_skill",
    "deactivate_skill",
    "get_skill",
    "list_skills",
    "router",
]

router = APIRouter()


class SkillActivateRequest(BaseModel):
    session_id: str = "default"
    load_into_context: bool = True
    max_resources: int = 200


class SkillDeactivateRequest(BaseModel):
    session_id: str = "default"


@router.get("/api/v1/skills")
async def list_skills(
    refresh: bool = False,
    session_id: str = "default",
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Return compact skill catalog and diagnostics for web/TUI clients."""
    return await skills.catalog(core, session_id, refresh=refresh)


@router.get("/api/v1/skills/{name}")
async def get_skill(
    name: str,
    max_resources: int = 200,
    session_id: str = "default",
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Inspect a skill's full SKILL.md content without activating it."""
    return await skills.detail(core, name, session_id, max_resources=max_resources)


@router.post("/api/v1/skills/{name}/activate")
async def activate_skill(
    name: str,
    request: SkillActivateRequest,
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Activate a skill and optionally inject it into session CONTEXT."""
    return await skills.activate(
        core,
        name,
        request.session_id,
        load_into_context=request.load_into_context,
        max_resources=request.max_resources,
    )


@router.post("/api/v1/skills/{name}/deactivate")
async def deactivate_skill(
    name: str,
    request: SkillDeactivateRequest,
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Deactivate a skill for a session and remove loaded CONTEXT when possible."""
    return await skills.deactivate(core, name, request.session_id)
