"""Use the tool runtime's skill catalog and bind context changes to one session."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.skills.renderer import list_skill_resources
from penguin.system.execution_context import get_current_execution_context
from penguin.system.runtime_events import wrap_opencode_event
from penguin.system.session_paths import is_session_id

if TYPE_CHECKING:
    from penguin.core import PenguinCore
    from penguin.skills.manager import SkillManager

__all__ = ["activate", "catalog", "deactivate", "detail"]

logger = logging.getLogger(__name__)


def _manager(core: PenguinCore) -> SkillManager:
    tools = getattr(core, "tool_manager", None)
    manager = (
        getattr(getattr(tools, "skill_tools", None), "manager", None)
        or getattr(tools, "skill_manager", None)
        or getattr(getattr(core, "conversation_manager", None), "skill_manager", None)
    )
    if manager is None:
        raise HTTPException(503, detail="Skills are not initialized")
    return manager


def _session(core: PenguinCore, requested: str, *, mutate: bool = False) -> str:
    """Never change another conversation through a shared SkillTools instance."""
    if not is_session_id(requested):
        raise HTTPException(400, detail="invalid_session_id")
    scope = get_current_execution_context()
    tools = getattr(getattr(core, "tool_manager", None), "skill_tools", None)
    manager = getattr(tools, "conversation_manager", None) or getattr(
        core, "conversation_manager", None
    )
    conversation = getattr(manager, "conversation", None)
    current = getattr(getattr(conversation, "session", None), "id", None)
    bound = scope and (scope.session_id or scope.conversation_id)
    sid = (bound or current or requested) if requested == "default" else requested
    if not is_session_id(sid):
        raise HTTPException(400, detail="invalid_session_id")
    if (
        (scope and scope.session_id and scope.session_id != sid)
        or (scope and scope.conversation_id and scope.conversation_id != sid)
        or (mutate and current and current != sid)
    ):
        raise HTTPException(409, detail="skill_session_mismatch")
    return sid


def _result(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = None
    if not isinstance(value, dict):
        raise HTTPException(500, detail="Invalid skill activation response")
    return value


async def _emit(core: PenguinCore, kind: str, **payload: Any) -> None:
    emit = getattr(getattr(core, "event_bus", None), "emit", None)
    if callable(emit):
        try:
            await emit("opencode_event", wrap_opencode_event(kind, payload))
        except Exception:
            logger.warning("Could not publish %s", kind)


async def catalog(
    core: PenguinCore, session_id: str, *, refresh: bool
) -> dict[str, Any]:
    """List available skills with active state for the selected session."""
    sid = _session(core, session_id)
    manager = _manager(core)
    if refresh:
        await asyncio.to_thread(manager.refresh)
    payload = manager.list_payload()
    active = set(manager.active_names(sid))
    payload["count"] = len(payload.get("skills", []))
    payload["diagnostic_count"] = len(payload.get("diagnostics", []))
    payload["active"] = sorted(active)
    payload["skills"] = [
        {**skill, "active": skill.get("name") in active}
        for skill in payload.get("skills", [])
    ]
    if refresh:
        await _emit(
            core,
            "skills.diagnostics",
            diagnostics=payload.get("diagnostics", []),
            diagnostic_count=payload["diagnostic_count"],
        )
    return payload


async def detail(
    core: PenguinCore, name: str, session_id: str, *, max_resources: int
) -> dict[str, Any]:
    """Inspect a skill's declaration and bounded resource listing."""
    sid = _session(core, session_id)
    manager = _manager(core)
    skill = manager.get(name)
    if skill is None:
        raise HTTPException(404, detail=f"Skill not found: {name}")
    return {
        "name": skill.name,
        "description": skill.description,
        "source": skill.source,
        "path": str(skill.path),
        "skill_file": str(skill.skill_file),
        "frontmatter": skill.frontmatter,
        "allowed_tools": skill.allowed_tools,
        "body": skill.body,
        "active": manager.is_active(name, sid),
        "resources": await asyncio.to_thread(
            list_skill_resources,
            skill,
            max_resources=max_resources,
        ),
    }


def _target(core: PenguinCore, name: str, sid: str) -> tuple[SkillManager, Any]:
    # Recheck the current conversation after waiting for an active turn.
    if _session(core, sid, mutate=True) != sid:
        raise HTTPException(409, detail="skill_session_mismatch")
    manager = _manager(core)
    if manager.get(name) is None:
        raise HTTPException(404, detail=f"Skill not found: {name}")
    return manager, getattr(getattr(core, "tool_manager", None), "skill_tools", None)


async def activate(
    core: PenguinCore,
    name: str,
    session_id: str,
    *,
    load_into_context: bool,
    max_resources: int,
) -> dict[str, Any]:
    """Activate an existing skill under the same gate as its transcript."""
    sid = _session(core, session_id, mutate=True)
    async with get_session_request_gate(core, sid):
        manager, tools = _target(core, name, sid)
        value = (
            tools.activate_skill(
                name=name, session_id=sid, load_into_context=load_into_context
            )
            if tools is not None
            else manager.activate(name, session_id=sid, max_resources=max_resources)
        )
        result = _result(value)
    await _emit(
        core,
        "skill.activated",
        sessionID=sid,
        skill=result.get("skill"),
        status=result.get("status"),
        duplicate=result.get("duplicate", False),
        load_into_context=load_into_context,
    )
    return result


async def deactivate(core: PenguinCore, name: str, session_id: str) -> dict[str, Any]:
    """Remove skill context only while the same session is still selected."""
    sid = _session(core, session_id, mutate=True)
    async with get_session_request_gate(core, sid):
        manager, tools = _target(core, name, sid)
        value = (
            tools.deactivate_skill(name=name, session_id=sid)
            if tools is not None
            else manager.deactivate(name, session_id=sid)
        )
        result = _result(value)
    await _emit(
        core,
        "skill.deactivated",
        sessionID=sid,
        skill=result.get("skill"),
        status=result.get("status"),
        was_active=result.get("was_active", False),
    )
    return result
