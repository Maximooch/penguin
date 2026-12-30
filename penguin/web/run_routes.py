"""Workspace-local inspection of durable execution attempts."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from penguin.project.exceptions import StorageError
from penguin.runtime import Run, Runs
from penguin.web.routes import get_core

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["run_router"]

run_router = APIRouter(prefix="/api/v1/runs", tags=["runs"])


async def _workspace(
    request: Request, core: Any = Depends(get_core)
) -> AsyncIterator[Runs]:
    if getattr(request.state, "auth_method", None) in {"link_service", "a2a_service"}:
        raise HTTPException(403, "A local workspace credential is required")
    runs = getattr(getattr(core, "project_manager", None), "runs", None)
    if not isinstance(runs, Runs):
        raise HTTPException(503, "Workspace Run history is unavailable")
    try:
        yield runs
    except StorageError as exc:
        raise HTTPException(503, "Workspace Run history is unavailable") from exc


def _find(runs: Runs, run_id: str) -> Run:
    run = runs.get(run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    return run


@run_router.get("")
def recent_runs(
    project_id: str | None = None,
    task_id: str | None = None,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    runs: Runs = Depends(_workspace),
) -> dict[str, Any]:
    """List attempts in descending start order within this workspace."""
    records = runs.list(
        project_id=project_id, task_id=task_id, status=status, limit=limit
    )
    return {"runs": [run.to_dict() for run in records]}


@run_router.get("/{run_id}")
def get_run(run_id: str, runs: Runs = Depends(_workspace)) -> dict[str, Any]:
    """Return the current durable state of one attempt."""
    return _find(runs, run_id).to_dict()


@run_router.get("/{run_id}/events")
def run_events(
    run_id: str,
    after: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(100, ge=1, le=500),
    runs: Runs = Depends(_workspace),
) -> dict[str, Any]:
    """Return committed transitions after a sequence cursor."""
    _find(runs, run_id)
    rows = runs.events(run_id, after=after, limit=limit)
    return {
        "events": [asdict(event) for event in rows],
        "next_after": rows[-1].sequence if rows else after,
    }


@run_router.post("/{run_id}/cancel")
def cancel_run(run_id: str, runs: Runs = Depends(_workspace)) -> dict[str, Any]:
    """Signal the owning executor and return its durable status."""
    try:
        run = runs.cancel(run_id)
    except ValueError as exc:
        raise HTTPException(409, "Run cannot accept cancellation") from exc
    if run is None:
        raise HTTPException(404, "Run not found")
    return run.to_dict()


@run_router.get("/{run_id}/evidence")
def run_evidence(run_id: str, runs: Runs = Depends(_workspace)) -> dict[str, Any]:
    """Return per-category outcomes without publishing commands or file paths."""
    _find(runs, run_id)
    return {"evidence": [item.public_view() for item in runs.evidence(run_id)]}
