"""Read-only, credential-scoped browser diagnostics."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response

from penguin.web.routes import get_core
from penguin.web.services.browser_status import browser_status

__all__ = ["browser_router"]

browser_router = APIRouter(prefix="/api/v1/browser", tags=["browser"])


@browser_router.get("/status")
async def status(
    request: Request,
    response: Response,
    session_id: str | None = Query(None, min_length=1, max_length=256),
    agent_id: str | None = Query(None, min_length=1, max_length=256),
    core: Any = Depends(get_core),
) -> dict[str, Any]:
    """Read observed state without starting, attaching to or changing a browser."""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Cookie, X-API-Key"
    return browser_status(
        getattr(core, "tool_manager", None),
        getattr(request.state, "auth_method", None),
        session_id,
        agent_id,
    )
