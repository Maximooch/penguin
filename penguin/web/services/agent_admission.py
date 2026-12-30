"""Agent API request validation and projection over the runtime controller."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, ConfigDict

from penguin.multi.spawn import AgentAdmissionService
from penguin.web.services.session_events import emit_session_created_event
from penguin.web.services.session_view import get_session_info

__all__ = ["AgentSpawnRequest", "create_agent"]

logger = logging.getLogger(__name__)


class AgentSpawnRequest(BaseModel):
    """Reject unknown fields and coercions before any runtime is reserved."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    parent: str | None = None
    display_name: str | None = None
    request_id: str | None = None
    model_config_id: str | None = None
    persona: str | None = None
    system_prompt: str | None = None
    share_session: bool = False
    share_context_window: bool = False
    context_policy: str | None = None
    isolation: str | None = None
    shared_cw_max_tokens: int | None = None
    shared_context_window_max_tokens: int | None = None
    model_overrides: dict[str, Any] | None = None
    model_output_max_tokens: int | None = None
    default_tools: list[str] | None = None
    activate: bool = False
    initial_prompt: str | None = None
    background: bool = False
    execution_timeout: float | None = None


async def create_agent(core: Any, request: AgentSpawnRequest) -> dict[str, Any]:
    """Create a primary agent or submit a child to the same service as tools."""
    options = request.model_dump(exclude_none=True, exclude={"activate"})
    if request.parent is not None:
        if request.activate and request.isolation == "worktree":
            raise ValueError("Worktree agents must run through their managed tasks")
        receipt = await AgentAdmissionService(core).spawn(options)
        result = receipt.payload()
        if result.get("error"):
            return result
        if request.activate and not receipt.replayed:
            core.set_active_agent(request.id)
        profile = core.get_agent_profile(request.id) or {"id": request.id}
        return {**profile, "admission": result}

    unsupported = request.model_fields_set - {
        "id",
        "parent",
        "activate",
        "initial_prompt",
        "system_prompt",
    }
    if any(options.get(key) not in (None, False) for key in unsupported):
        raise ValueError("Child runtime options require a parent")
    core.ensure_agent_conversation(request.id, system_prompt=request.system_prompt)
    if request.activate:
        core.set_active_agent(request.id)
    if request.initial_prompt:
        await core.send_to_agent(request.id, request.initial_prompt)
    conversation = core.conversation_manager.get_agent_conversation(request.id)
    session_id = getattr(getattr(conversation, "session", None), "id", None)
    if isinstance(session_id, str) and session_id:
        try:
            info = get_session_info(core, session_id)
            if isinstance(info, dict):
                await emit_session_created_event(core, info)
        except Exception:
            logger.warning("Could not announce the new primary agent session")
    return core.get_agent_profile(request.id) or {"id": request.id}
