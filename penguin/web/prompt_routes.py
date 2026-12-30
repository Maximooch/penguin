"""Discover and edit content-free prompt preferences on existing sessions."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from penguin.prompt.controls import (
    PromptConflict,
    PromptMissing,
    PromptOptions,
    PromptSettings,
    PromptUnavailable,
    PromptUpdate,
    prompt_options,
)
from penguin.prompt.service import get_prompt_settings, update_prompt_settings
from penguin.security.approval_owner import approval_owner
from penguin.web.routes import get_core

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["prompt_router"]


def _require_caller(request: Request) -> None:
    """Service identities and anonymous connections cannot own preferences."""
    if (
        getattr(request.state, "auth_method", None)
        not in {"startup_token", "api_key", "session", "jwt"}
        or not approval_owner()
    ):
        raise HTTPException(403, "A signed-in user is required")


prompt_router = APIRouter(
    prefix="/api/v1", tags=["prompt"], dependencies=[Depends(_require_caller)]
)


@contextmanager
def _operation() -> Iterator[None]:
    try:
        yield
    except PromptConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except PromptMissing:
        raise HTTPException(404, "Session not found") from None
    except PromptUnavailable:
        raise HTTPException(503, "Prompt settings unavailable") from None


@prompt_router.get("/prompt/options")
async def supported_prompt_options() -> PromptOptions:
    """List selectable dimensions and each work mode's recommended capability."""
    return prompt_options()


@prompt_router.get("/session/{session_id}/prompt")
async def read_prompt_settings(
    session_id: str, agent_id: str = "default", core: Any = Depends(get_core)
) -> PromptSettings:
    """Inspect the active settings without exposing system or overlay text."""
    with _operation():
        return await get_prompt_settings(core, session_id, agent_id=agent_id)


@prompt_router.patch("/session/{session_id}/prompt")
async def change_prompt_settings(
    session_id: str,
    update: PromptUpdate,
    agent_id: str = "default",
    core: Any = Depends(get_core),
) -> PromptSettings:
    """Require the current revision and apply changes to future turns."""
    with _operation():
        return await update_prompt_settings(core, session_id, update, agent_id=agent_id)
