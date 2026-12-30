"""Constrain memory tools and records to the active workspace and caller."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.config_memory import memory_settings, tool_settings
from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context_dict

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "MEMORY_TOOLS",
    "MemoryScope",
    "memory_tool_allowed",
    "private_agent",
]

MEMORY_TOOLS = frozenset(
    {"memory_search", "reindex_workspace", "add_summary_note", "add_declarative_note"}
)
_SCOPE_FIELD = "_penguin_memory_scope"


def private_agent(core: Any, agent_id: str, session_id: str | None) -> bool:
    """Exclude detached child sessions even when only a conversation ID is bound."""
    cm = getattr(core, "conversation_manager", None)
    parents = getattr(cm, "sub_agent_parent", None)
    if not isinstance(parents, dict):
        return False
    agents = getattr(cm, "agent_sessions", {})
    for child, parent in tuple(parents.items()):
        conversation = agents.get(child)
        if conversation is not None and conversation is agents.get(parent):
            continue
        child_session = getattr(conversation, "session", None)
        if child == agent_id or (
            session_id and session_id == getattr(child_session, "id", None)
        ):
            return True
    return False


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MemoryScope:
    """Server-owned routing facts, separate from any caller-supplied metadata."""

    workspace: Path
    project: Path | None
    owner: str | None
    session_id: str | None
    agent_id: str

    @classmethod
    def capture(
        cls, manager: Any, context: dict[str, Any] | None = None
    ) -> MemoryScope:
        """Honor the live request even if a nested call supplies different IDs."""
        current = get_current_execution_context_dict() or {}
        supplied = context or {}
        sessions = {
            ctx.get(key)
            for ctx in (current, supplied)
            for key in ("session_id", "conversation_id")
            if ctx.get(key)
        }
        if len(sessions) > 1:
            raise PermissionError("Conflicting memory session")
        session = next(iter(sessions), None)
        agent = current.get("agent_id") or supplied.get("agent_id") or "default"
        if private_agent(getattr(manager, "_core", None), agent, session):
            raise PermissionError("Memory is unavailable in an isolated child")
        root = Path(getattr(manager, "workspace_root", ".")).expanduser().resolve()
        workspace = current.get("workspace_root") or supplied.get("workspace_root")
        if workspace and Path(workspace).expanduser().resolve() != root:
            raise PermissionError("Conflicting memory workspace")
        roots = current.get("allowed_roots")
        if roots is None:
            roots = supplied.get("allowed_roots")
        if roots is not None and not any(
            root.is_relative_to(Path(path)) for path in roots
        ):
            raise PermissionError("Memory workspace is outside the execution scope")
        owner = approval_owner()
        project = current.get("project_root") or getattr(manager, "project_root", None)
        return cls(
            root,
            Path(project).expanduser().resolve() if project else None,
            _fingerprint(owner) if owner else None,
            session,
            agent,
        )

    def _binding(self) -> dict[str, Any]:
        return {
            "workspace": _fingerprint(os.path.normcase(str(self.workspace))),
            "owner": self.owner,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
        }

    def _matches_metadata(self, metadata: Mapping[str, Any]) -> bool:
        for key in ("session_id", "conversation_id"):
            if key in metadata and metadata[key] != self.session_id:
                return False
        if "agent_id" in metadata and metadata["agent_id"] != self.agent_id:
            return False
        for key in ("workspace_path", "workspace_root"):
            if key in metadata and Path(metadata[key]).resolve() != self.workspace:
                return False
        if any(
            key in metadata
            for key in ("owner_id", "tenant_id", "owner_user_id", "user_id")
        ):
            # No trusted mapping from arbitrary provider labels to verified
            # credentials exists. Never accept an identity asserted in metadata.
            return False
        path = metadata.get("path") or metadata.get("file_path")
        if path:
            source = (self.workspace / path).resolve()
            if not source.is_relative_to(self.workspace) and (
                self.project is None or not source.is_relative_to(self.project)
            ):
                return False
            if source.is_relative_to(self.workspace / "conversations"):
                # Raw session JSON can contain private system text and tool data.
                # The dedicated conversation archive has a redacted projection.
                return False
        return True

    def bind(self, metadata: dict[str, Any] | None) -> dict[str, Any]:
        """Stamp a new entry from server-owned scope, rejecting forged claims."""
        public = dict(metadata or {})
        if _SCOPE_FIELD in public or not self._matches_metadata(public):
            raise PermissionError("Invalid memory metadata")
        return {**public, _SCOPE_FIELD: self._binding()}

    def visible(self, row: Any) -> dict[str, Any] | None:
        """Hide stale or foreign entries and remove internal ownership metadata."""
        if not isinstance(row, dict):
            return None
        metadata = row.get("metadata", {})
        if not isinstance(metadata, dict):
            return None
        public = dict(metadata)
        binding = public.pop(_SCOPE_FIELD, None)
        try:
            if not self._matches_metadata(row) or not self._matches_metadata(public):
                return None
            if "conversations" in (row.get("categories") or ()):
                return None
            if binding is None:
                # Unlabelled records belong to the original local workspace.
                if self.owner is not None or _SCOPE_FIELD in metadata:
                    return None
            else:
                expected = self._binding()
                if isinstance(binding, dict) and binding.get("session_id") is None:
                    expected["session_id"] = None
                if binding != expected:
                    return None
        except (OSError, TypeError, ValueError, RuntimeError):
            return None
        return {**row, **({"metadata": public} if "metadata" in row else {})}


def memory_tool_allowed(
    manager: Any, name: str, context: dict[str, Any] | None = None
) -> bool:
    """Use the same opt-outs and caller checks before discovery and dispatch."""
    if name not in MEMORY_TOOLS and name != "analyze_codebase":
        return True
    config = getattr(manager, "config", {})
    try:
        if not tool_settings(config)["allow_memory_tools"]:
            return False
        if name == "analyze_codebase":
            return True
        if not memory_settings(config)["enabled"]:
            return False
        scope = MemoryScope.capture(manager, context)
        if name in {"add_summary_note", "add_declarative_note"}:
            # These legacy workspace files have no per-tenant ownership.
            return scope.owner is None and scope.agent_id == "default"
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    return True
