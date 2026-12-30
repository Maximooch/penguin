"""Read-only execution-environment projections for the current workspace."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from penguin.environments import (
    EnvironmentFailure,
    EnvironmentManager,
    EnvironmentMissing,
)
from penguin.environments.manager import workspace_for
from penguin.web.routes import get_core

__all__ = ["environment_router"]

environment_router = APIRouter(prefix="/api/v1/environments", tags=["environments"])


def _manager(request: Request, core: Any) -> EnvironmentManager:
    if getattr(request.state, "auth_method", None) == "link_service":
        raise HTTPException(403, "A local workspace credential is required")
    return EnvironmentManager(workspace_for(core))


@environment_router.get("")
async def recent_environments(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    core: Any = Depends(get_core),
) -> dict[str, Any]:
    """Project lifecycle and review counts without enumerating host paths."""
    try:
        store = _manager(request, core).store
        records = await asyncio.to_thread(store.list, limit=limit)
    except (EnvironmentFailure, OSError) as exc:
        raise HTTPException(503, "Environment registry unavailable") from exc
    return {"environments": [record.public_view() for record in records]}


@environment_router.get("/{environment_id}")
async def environment_status(
    request: Request, environment_id: str, core: Any = Depends(get_core)
) -> dict[str, Any]:
    """Return the recorded checkout status and recent, bounded lifecycle history."""
    try:
        store = _manager(request, core).store
        record = await asyncio.to_thread(store.get, environment_id)
        events = await asyncio.to_thread(store.events, environment_id)
    except EnvironmentMissing as exc:
        raise HTTPException(404, "Environment not found") from exc
    except (EnvironmentFailure, OSError) as exc:
        raise HTTPException(503, "Environment registry unavailable") from exc
    return {**record.public_view(), "events": events}
