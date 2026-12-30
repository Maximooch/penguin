"""Resolve archive command restrictions from trusted process and request state."""

from __future__ import annotations

import os
from typing import Any

from penguin.memory.access import private_agent
from penguin.security.kernel_sandbox import active_kernel_sandbox_mode
from penguin.security.session_access import ToolScopeMismatch, bind_tool_scope
from penguin.system.execution_context import get_current_execution_context_dict

__all__ = ["archive_protection_enabled", "protected_command_scope", "restricted_actor"]


def archive_protection_enabled() -> bool:
    """Read only process configuration, never environment overrides from a tool."""
    setting = os.getenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "").strip().casefold()
    return setting not in {"", "off", "false", "no", "0"}


def protected_command_scope(
    manager: Any | None = None, context: dict[str, Any] | None = None
) -> bool:
    """Require OS protection for a restricted launch, even for raw executors.

    An isolated child cannot relax the parent's mode. An executor without the
    agent registry cannot prove that a named agent shares the caller's session.
    """
    return (
        archive_protection_enabled()
        or active_kernel_sandbox_mode() != "off"
        or restricted_actor(manager, context)
    )


def restricted_actor(
    manager: Any | None = None, context: dict[str, Any] | None = None
) -> bool:
    """Reject conflicting and detached identities before evaluating kernel support."""
    try:
        scope = bind_tool_scope(get_current_execution_context_dict(), context)
    except ToolScopeMismatch:
        return True
    agent_id = scope.get("agent_id") or "default"
    session_id = scope.get("session_id") or scope.get("conversation_id")
    core = getattr(manager, "_core", None)
    if core is None and agent_id != "default":
        return True
    return private_agent(core, agent_id, session_id)
