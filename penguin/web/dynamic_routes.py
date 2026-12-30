"""HTTP surface for explicitly approved read-only workflows."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field

from penguin.orchestration.dynamic.schema import AuditRequest, StrictModel
from penguin.web.routes import get_core
from penguin.web.services import dynamic_workflows as service

__all__ = ["dynamic_router"]

dynamic_router = APIRouter(prefix="/api/v1/workflows", tags=["dynamic workflows"])


class ApprovalRequest(StrictModel):
    """Approval is always bound to the presented plan, including any resume."""

    plan_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    resume: bool = False


class StartRequest(ApprovalRequest):
    """Start a previously reviewed proposal by ID and exact digest."""

    workflow_id: str = Field(pattern=r"^dyn_[a-f0-9]{32}$")


@dynamic_router.post("/dynamic/plan")
async def plan(
    request: Request, body: AuditRequest, core: Any = Depends(get_core)
) -> dict[str, Any]:
    """Generate and persist an unapproved read-only audit for review."""
    with service.access(request, core) as (workflows, actor):
        return await workflows.plan(body, actor)


@dynamic_router.post("/dynamic")
async def create(
    request: Request,
    body: AuditRequest | StartRequest,
    core: Any = Depends(get_core),
) -> dict[str, Any]:
    """Create a pending proposal or start one already reviewed by this owner."""
    with service.access(request, core) as (workflows, actor):
        if isinstance(body, AuditRequest):
            return await workflows.plan(body, actor)
        result = await workflows.approve(
            body.workflow_id, actor, body.plan_digest, resume=body.resume
        )
        return result.public()


@dynamic_router.get("/dynamic")
async def recent(
    request: Request,
    limit: int = Query(50, ge=1, le=100),
    core: Any = Depends(get_core),
) -> dict[str, Any]:
    """List statuses owned by the caller without copying child transcripts."""
    with service.access(request, core) as (workflows, actor):
        return {"workflows": await workflows.list(actor, limit)}


@dynamic_router.get("/{workflow_id}/preview")
async def preview(
    request: Request, workflow_id: str, core: Any = Depends(get_core)
) -> dict[str, Any]:
    """Show the exact plan again only when its approved scope still matches."""
    with service.access(request, core) as (workflows, actor):
        return await workflows.preview(workflow_id, actor)


@dynamic_router.post("/{workflow_id}/approve")
async def approve(
    request: Request,
    workflow_id: str,
    body: ApprovalRequest,
    core: Any = Depends(get_core),
) -> dict[str, Any]:
    """Start or resume after rechecking the original scope and plan identity."""
    with service.access(request, core) as (workflows, actor):
        state = await workflows.approve(
            workflow_id, actor, body.plan_digest, resume=body.resume
        )
        return state.public()


@dynamic_router.get("/{workflow_id}/artifacts")
async def artifacts(
    request: Request, workflow_id: str, core: Any = Depends(get_core)
) -> dict[str, Any]:
    """Index structured handoffs and their content digests."""
    with service.access(request, core) as (workflows, actor):
        state = await workflows.get(workflow_id, actor)
        return {"artifacts": [item.index() for item in state.artifacts]}


@dynamic_router.get("/{workflow_id}/events")
async def progress(
    request: Request,
    workflow_id: str,
    after: int = Query(0, ge=0, le=2**63 - 1),
    core: Any = Depends(get_core),
) -> dict[str, Any]:
    """Read a bounded page of committed lifecycle events."""
    with service.access(request, core) as (workflows, actor):
        items = await asyncio.to_thread(
            workflows.store.events, workflow_id, actor, after
        )
        return {
            "events": items,
            "next_after": items[-1]["sequence"] if items else after,
        }


@dynamic_router.get("/{workflow_id}/events/stream")
async def stream(
    request: Request,
    workflow_id: str,
    after: int = Query(0, ge=0, le=2**63 - 1),
    core: Any = Depends(get_core),
) -> StreamingResponse:
    """Stream committed progress until pause, interruption or terminal state."""
    with service.access(request, core) as (workflows, actor):
        await workflows.get(workflow_id, actor)
        start = service.cursor(request, after)
        return StreamingResponse(
            service.events(workflows, workflow_id, actor, start),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
