"""Thin agent, history and coordination HTTP adapters."""

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket

from penguin.core import PenguinCore
from penguin.utils.errors import AgentNotFoundError
from penguin.web.dependencies import get_core
from penguin.web.middleware.auth import accept_websocket, require_websocket_auth
from penguin.web.schemas.agents import (
    AgentDelegateRequest,
    AgentPatchRequest,
    AgentRegister,
    CoordBroadcast,
    CoordRoleChain,
    CoordRoleSend,
    CoordRRWorkflow,
    HumanReplyRequest,
    MessageEnvelope,
    ToAgentRequest,
    ToHumanRequest,
)
from penguin.web.services import agents, session_admission
from penguin.web.services.agent_admission import (
    AgentSpawnRequest,
    create_agent as create_agent_service,
)
from penguin.web.services.agent_control import (
    AgentControlRequest,
    apply_agent_control,
    remove_agent as remove_agent_service,
)
from penguin.web.services.conversations import conversation_history_payload
from penguin.web.services.http_errors import operation
from penguin.web.services.telemetry import stream_telemetry

__all__ = [
    "api_conversation_history",
    "api_coord_broadcast",
    "api_coord_role_chain",
    "api_coord_rr",
    "api_coord_send_role",
    "api_human_reply",
    "api_to_agent",
    "api_to_human",
    "control_child_agent",
    "create_agent",
    "delegate_to_agent",
    "delete_agent",
    "get_agent",
    "get_agent_current_history",
    "get_telemetry",
    "list_agent_sessions",
    "list_agents",
    "patch_agent",
    "post_message",
    "register_agent",
    "router",
    "telemetry_ws",
]
router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api/v1/conversations/{conversation_id}/history", response_model=None)
async def api_conversation_history(
    conversation_id: str,
    include_system: bool = True,
    limit: int | None = None,
    core: PenguinCore = Depends(get_core),
    # Optional filters (kept for backwards compatibility)
    agent_id: str | None = None,
    channel: str | None = None,
    message_type: str | None = None,
) -> Any:
    """Get conversation history with an explicit envelope and optional filters.

    Returns an object with the conversation_id and filtered messages to provide a
    stable shape for API consumers. Optional filters (agent_id, channel,
    message_type) are supported for compatibility with earlier versions.
    """
    try:
        return await asyncio.to_thread(
            conversation_history_payload,
            core,
            conversation_id,
            include_system=include_system,
            limit=limit,
            agent_id=agent_id,
            channel=channel,
            message_type=message_type,
        )
    except session_admission.SessionAdmissionError as exc:
        return exc.response()
    except Exception as e:
        logger.error("Conversation history error (%s)", type(e).__name__)
        raise HTTPException(
            status_code=500, detail="Failed to retrieve conversation history"
        ) from e


@router.get("/api/v1/agents/{agent_id}/history", response_model=None)
async def get_agent_current_history(
    agent_id: str,
    core: PenguinCore = Depends(get_core),
    include_system: bool = True,
    limit: int | None = None,
) -> list[Any]:
    return await agents.history(
        core, agent_id, include_system=include_system, limit=limit
    )


@router.get("/api/v1/agents/{agent_id}/sessions", response_model=None)
async def list_agent_sessions(
    agent_id: str, core: PenguinCore = Depends(get_core)
) -> list[Any]:
    return await agents.sessions(core, agent_id)


@router.get("/api/v1/telemetry", response_model=None)
async def get_telemetry(
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    with operation("Telemetry collection"):
        return await core.get_telemetry_summary()


@router.websocket("/api/v1/ws/telemetry")
async def telemetry_ws(
    websocket: WebSocket,
    core: PenguinCore = Depends(get_core),
) -> None:
    await require_websocket_auth(websocket)
    await accept_websocket(websocket)
    await stream_telemetry(websocket, core)


@router.get("/api/v1/agents", response_model=None)
async def list_agents(
    core: PenguinCore = Depends(get_core), simple: bool | None = None
) -> dict[str, Any] | list[Any]:
    """List registered agents.

    - Default: return full roster (JSON list) from core.get_agent_roster().
    - When simple=true: return {"agents": [{agent_id, conversation_id}]} (legacy shape).
    """
    return agents.roster(core, simple=bool(simple))


@router.post("/api/v1/agents", response_model=None)
async def create_agent(
    req: AgentSpawnRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    agents.validate_agent_id(req.id)
    try:
        return await create_agent_service(core, req)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        logger.warning("Agent admission failed (%s)", type(error).__name__)
        raise HTTPException(status_code=500, detail="Failed to create agent") from error


@router.post("/api/v1/agents/{agent_id}/control")
async def control_child_agent(
    agent_id: str, req: AgentControlRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Pause, resume or delete a child, or cancel or restart a specific task."""
    agents.validate_agent_id(agent_id)
    try:
        return await apply_agent_control(core, agent_id, req)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.delete("/api/v1/agents/{agent_id}", response_model=None)
async def delete_agent(
    agent_id: str,
    core: PenguinCore = Depends(get_core),
    preserve_conversation: bool = True,
) -> dict[str, Any]:
    agents.validate_agent_id(agent_id)
    try:
        return await remove_agent_service(core, agent_id, preserve_conversation)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve)) from ve
    except Exception as e:
        logger.warning("Agent deletion failed (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to delete agent") from e


@router.get("/api/v1/agents/{agent_id}", response_model=None)
async def get_agent(
    agent_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    agents.validate_agent_id(agent_id)
    prof = core.get_agent_profile(agent_id)
    if not prof:
        raise HTTPException(
            404, detail={"error": AgentNotFoundError(agent_id).to_dict()}
        )
    return prof


@router.patch("/api/v1/agents/{agent_id}", response_model=None)
async def patch_agent(
    agent_id: str, req: AgentPatchRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    agents.validate_agent_id(agent_id)
    if req.paused is None:
        raise HTTPException(status_code=400, detail="No changes provided")
    try:
        core.set_agent_paused(agent_id, bool(req.paused))
        return core.get_agent_profile(agent_id) or {"id": agent_id}
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as e:
        logger.warning("Agent update failed (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to update agent") from e


@router.post(
    "/api/v1/agents/{agent_id}/delegate",
    response_model=None,
    description=(
        "Convenience wrapper around POST /messages for parent→child delegation.\n\n"
        "Records a delegation event on parent/child (best-effort) and routes the "
        "content to the child."
    ),
)
async def delegate_to_agent(
    agent_id: str, req: AgentDelegateRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Send a message to a child and record parent-child delegation."""
    return await agents.delegate(core, agent_id, req)


@router.post("/api/v1/messages", response_model=None)
async def post_message(
    req: MessageEnvelope, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    return await agents.send(core, req)


@router.post("/api/v1/agents/{agent_id}/register", response_model=None)
async def register_agent(
    agent_id: str, req: AgentRegister, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    with operation("Agent registration"):
        agents.validate_agent_id(agent_id)
        core.get_coordinator().register_existing(agent_id, role=req.role)
        return {"ok": True}


@router.post("/api/v1/messages/to-agent", response_model=None)
async def api_to_agent(
    req: ToAgentRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    agents.validate_agent_id(req.agent_id)
    with operation("to agent"):
        ok = await core.send_to_agent(
            req.agent_id,
            req.content,
            message_type=req.message_type or "message",
            metadata=req.metadata,
            channel=req.channel,
        )
        return {"ok": ok}


@router.post("/api/v1/messages/to-human", response_model=None)
async def api_to_human(
    req: ToHumanRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    with operation("to human"):
        ok = await core.send_to_human(
            req.content,
            message_type=req.message_type or "status",
            metadata=req.metadata,
            channel=req.channel,
        )
        return {"ok": ok}


@router.post("/api/v1/messages/human-reply", response_model=None)
async def api_human_reply(
    req: HumanReplyRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    agents.validate_agent_id(req.agent_id)
    with operation("human reply"):
        ok = await core.human_reply(
            req.agent_id,
            req.content,
            message_type=req.message_type or "message",
            metadata=req.metadata,
            channel=req.channel,
        )
        return {"ok": ok}


@router.post("/api/v1/coord/send-role", response_model=None)
async def api_coord_send_role(
    req: CoordRoleSend, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    with operation("coord send role"):
        coord = core.get_coordinator()
        target = await coord.send_to_role(
            req.role, req.content, message_type=req.message_type or "message"
        )
        return {"ok": True, "target": target}


@router.post("/api/v1/coord/broadcast", response_model=None)
async def api_coord_broadcast(
    req: CoordBroadcast, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    with operation("coord broadcast"):
        coord = core.get_coordinator()
        sent = await coord.broadcast(
            req.roles, req.content, message_type=req.message_type or "message"
        )
        return {"ok": True, "sent": sent}


@router.post("/api/v1/coord/rr-workflow", response_model=None)
async def api_coord_rr(
    req: CoordRRWorkflow, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    with operation("coord rr"):
        coord = core.get_coordinator()
        await coord.simple_round_robin_workflow(req.prompts, role=req.role)
        return {"ok": True}


@router.post("/api/v1/coord/role-chain", response_model=None)
async def api_coord_role_chain(
    req: CoordRoleChain, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    with operation("coord role chain"):
        coord = core.get_coordinator()
        await coord.role_chain_workflow(req.content, roles=req.roles)
        return {"ok": True}
