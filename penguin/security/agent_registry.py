"""Runtime-local agent registration and inherited tool restrictions."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.security.agent_permissions import (
    AgentPermissionConfig,
    AgentPermissionPolicy,
)
from penguin.security.tool_capabilities import ToolCapabilityPolicy

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

__all__ = ["AgentPolicyRegistry", "agent_registry_for"]


@dataclass(frozen=True)
class _Registration:
    policy: AgentPermissionPolicy
    tools: ToolCapabilityPolicy
    revision: str | None


class AgentPolicyRegistry:
    """Keep identically named agents in different runtimes independent."""

    def __init__(self, canonical_name: Callable[[str], str]) -> None:
        self._canonical_name = canonical_name
        self._lock = RLock()
        self._agents = {
            "default": _Registration(
                AgentPermissionPolicy("default", AgentPermissionConfig()),
                ToolCapabilityPolicy(None),
                None,
            )
        }

    def get(self, agent_id: str) -> AgentPermissionPolicy | None:
        """Look up the policy without granting implicit access on a miss."""
        with self._lock:
            record = self._agents.get(agent_id)
            return record.policy if record else None

    def snapshot_permissions(self, agent_id: str) -> dict[str, Any]:
        """Preserve all independent path intersections across a restart."""
        with self._lock:
            policy = self._agents[agent_id].policy.agent_config
            return {
                **policy.to_dict(),
                "parent_path_groups": [
                    list(group) for group in policy._inherited_paths
                ],
            }

    def revision(self, agent_id: str) -> str | None:
        """Distinguish a reused agent ID from a previous live registration."""
        with self._lock:
            record = self._agents.get(agent_id)
            return record.revision if record else None

    def capabilities(
        self, agent_id: str, startup: ToolCapabilityPolicy, *, require_registered: bool
    ) -> ToolCapabilityPolicy:
        """Intersect a registered agent's tools with the startup boundary."""
        with self._lock:
            record = self._agents.get(agent_id)
            if record is None:
                return startup.restrict(frozenset()) if require_registered else startup
            return startup.restrict(record.tools.allowed_names)

    def register(
        self,
        agent_id: str,
        permissions: dict[str, Any] | None = None,
        *,
        parent_agent_id: str | None = None,
        default_tools: Sequence[str] | None = None,
        persona_tools: Sequence[str] | None = None,
        saved_permissions: dict[str, Any] | None = None,
    ) -> None:
        """Publish one policy atomically after validating every restriction.

        Repeated registration can only restrict an existing live identity.
        Omitted tool lists inherit, while an explicit empty list means no tools.
        """
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("An agent ID is required")
        config = AgentPermissionConfig.from_dict(deepcopy(permissions or {}))
        tools = ToolCapabilityPolicy(None)
        for names in (persona_tools, default_tools):
            if names is None:
                continue
            if isinstance(names, str) or not all(
                isinstance(name, str) and name.strip() for name in names
            ):
                raise ValueError("Agent tools must be a list of nonempty names")
            tools = tools.restrict(frozenset(self._canonical_name(n) for n in names))

        with self._lock:
            parents = {p for p in (parent_agent_id, config.inherit_from) if p}
            if agent_id in self._agents:
                parents.add(agent_id)
            for parent_id in sorted(parents):
                parent = self._agents.get(parent_id)
                if parent is None:
                    raise ValueError(f"Agent '{parent_id}' has no registered policy")
                config = parent.policy.agent_config.refine(config)
                tools = tools.restrict(parent.tools.allowed_names)
            if saved_permissions is not None:
                saved = AgentPermissionConfig.from_dict(saved_permissions)
                saved._inherited_paths = tuple(
                    tuple(paths)
                    for paths in saved_permissions.get("parent_path_groups", ())
                )
                config = saved.refine(config)
            self._agents[agent_id] = _Registration(
                AgentPermissionPolicy(agent_id, config), tools, uuid4().hex
            )

    def unregister(self, agent_id: str) -> None:
        """Revoke a non-root identity, including when its chat is preserved."""
        if agent_id != "default":
            with self._lock:
                self._agents.pop(agent_id, None)


def agent_registry_for(core: Any) -> AgentPolicyRegistry | None:
    """Get a core's registry when it owns a Penguin tool manager."""
    registry = getattr(getattr(core, "tool_manager", None), "agent_policies", None)
    return registry if isinstance(registry, AgentPolicyRegistry) else None
