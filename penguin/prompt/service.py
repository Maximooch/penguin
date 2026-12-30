"""Read and update prompt dimensions for the exact requested session and agent."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from penguin.security.permission_engine import Operation
from penguin.security.tool_permissions import get_tool_operations
from penguin.system.execution_context import get_current_execution_context
from penguin.system.session_paths import is_session_id

from .controls import (
    CapabilityStatus,
    PromptDimensions,
    PromptMissing,
    PromptSettings,
    PromptUnavailable,
    PromptUpdate,
)
from .profiles import get_work_mode_profile
from .session import prompt_sessions

__all__ = ["get_prompt_settings", "update_prompt_settings"]

logger = logging.getLogger(__name__)


def _capabilities(
    manager: Any, session_id: str, agent_id: str, work_mode: str
) -> CapabilityStatus:
    """Report the configured ceiling, without asking for or exercising a grant."""
    recommended = get_work_mode_profile(work_mode).capability_profile

    def describe(available: str) -> CapabilityStatus:
        return CapabilityStatus(
            recommended=recommended,
            available=available,
            mismatch=None if available == "unknown" else recommended != available,
        )

    if manager is None:
        return describe("no_tools")
    effective = getattr(manager, "effective_tool_policy", None)
    if not callable(effective):
        return describe("unknown")
    policy = effective({"session_id": session_id, "agent_id": agent_id})
    permitted = policy.allowed_names
    if permitted == frozenset():
        return describe("no_tools")

    registry = getattr(manager, "agent_policies", None)
    agent_policy = registry.get(agent_id) if registry is not None else None
    agent = getattr(agent_policy, "agent_config", None)
    security = getattr(manager, "_permission_enabled", True)
    enforcer = getattr(manager, "permission_enforcer", None) if security else None
    mode = getattr(enforcer, "mode", None)
    mode = getattr(mode, "value", mode)
    if security and mode not in {"read_only", "workspace", "full"}:
        return describe("unknown")
    read_only = security and (
        mode == "read_only" or getattr(agent, "mode", None) == "read_only"
    )
    if permitted is None:
        if security and agent and agent.operations is not None:
            operations = [
                op for op in Operation if agent.is_operation_allowed(op.value)
            ]
            if not operations:
                return describe("no_tools")
            read_only |= all(Operation.is_read_only(op) for op in operations)
        return describe("read_only" if read_only else "full")

    known = False
    for name in permitted:
        if not policy.allows(name, name):
            continue
        operations = get_tool_operations(name)
        if not operations:
            continue
        if (
            security
            and agent
            and not all(agent.is_operation_allowed(op.value) for op in operations)
        ):
            continue
        if any(not Operation.is_read_only(op) for op in operations):
            if not read_only:
                return describe("full")
            continue
        known = True
    return describe("read_only" if known else "no_tools")


def _select(
    core: Any, session_id: str, agent_id: str, update: PromptUpdate | None
) -> tuple[PromptSettings, dict[str, Any] | None]:
    scope = get_current_execution_context()
    if not is_session_id(session_id) or not is_session_id(agent_id):
        raise PromptMissing("Session not found")
    if scope is not None and (
        scope.session_id not in (None, session_id)
        or scope.conversation_id not in (None, session_id)
        or scope.agent_id not in (None, agent_id)
    ):
        raise PromptMissing("Session not found")
    sessions = prompt_sessions(core)
    if sessions is None:
        raise PromptUnavailable("Prompt settings are unavailable")
    engine = getattr(core, "engine", None)
    agents = getattr(engine, "agents", {})
    agent = agents.get(agent_id) if isinstance(agents, dict) else None
    client = getattr(agent, "api_client", None) or getattr(core, "api_client", None)
    manager = getattr(agent, "tool_manager", None) or getattr(
        core, "tool_manager", None
    )
    explicit = getattr(client, "system_prompt", None)
    snapshot, revision, event = sessions.select(
        (session_id, agent_id),
        update,
        explicit=explicit if isinstance(explicit, str) else None,
    )
    dimensions = PromptDimensions.from_composition(snapshot.composition)
    try:
        capabilities = _capabilities(
            manager, session_id, agent_id, dimensions.work_mode
        )
    except Exception as exc:
        # A diagnostic failure must never turn a committed update into an error.
        logger.warning("Prompt capability lookup failed (%s)", type(exc).__name__)
        capabilities = CapabilityStatus(
            recommended=get_work_mode_profile(dimensions.work_mode).capability_profile,
            available="unknown",
            mismatch=None,
        )
    return PromptSettings(
        session_id=session_id,
        agent_id=agent_id,
        dimensions=dimensions,
        revision=revision,
        capabilities=capabilities,
        fingerprint=snapshot.rendered.fingerprint,
        sections=snapshot.rendered.sections,
        custom=snapshot.custom,
    ), event


async def get_prompt_settings(
    core: Any, session_id: str, *, agent_id: str = "default"
) -> PromptSettings:
    """Read without changing the active conversation or generating a model call."""
    result, _ = await asyncio.to_thread(_select, core, session_id, agent_id, None)
    return result


async def update_prompt_settings(
    core: Any,
    session_id: str,
    update: PromptUpdate,
    *,
    agent_id: str = "default",
) -> PromptSettings:
    """Apply an optimistic update and publish the same durable event live."""
    if not isinstance(update, PromptUpdate):
        raise TypeError("A validated PromptUpdate is required")
    result, event = await asyncio.to_thread(_select, core, session_id, agent_id, update)
    emit = getattr(getattr(core, "event_bus", None), "emit", None)
    if event is not None and callable(emit):
        try:
            await emit("opencode_event", event)
        except Exception as exc:
            logger.warning("Prompt notification failed (%s)", type(exc).__name__)
    return result
