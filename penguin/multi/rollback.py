"""Cleanup for a failed admission. Only fresh, isolated sessions are disposable."""

from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

from penguin.security.agent_registry import agent_registry_for

__all__ = ["AdmissionSnapshot", "discard_fresh_session"]

logger = logging.getLogger(__name__)


def discard_fresh_session(manager: Any, agent_id: str) -> None:
    """Remove one freshly allocated session, leaving historical sessions intact."""
    from penguin.system.session_manager import SessionManager

    stores = getattr(manager, "agent_session_managers", None)
    conversations = getattr(manager, "agent_sessions", None)
    if not isinstance(stores, dict) or not isinstance(conversations, dict):
        return
    store = stores.get(agent_id)
    if not isinstance(store, SessionManager) or any(
        other is store for key, other in stores.items() if key != agent_id
    ):
        return
    session = getattr(conversations.get(agent_id), "session", None)
    if session is None or session is not store.current_session:
        return
    try:
        if not store.delete_session(session.id):
            logger.error("Failed to remove uncommitted child session %s", session.id)
    finally:
        store.close()


class AdmissionSnapshot:
    """Track precisely the shared state that a new child can mutate."""

    def __init__(
        self, core: Any, agent_id: str, parent: str, share_session: bool
    ) -> None:
        self.core = core
        self.agent_id = agent_id
        self.parent = parent
        self.share_session = share_session
        self.manager = getattr(core, "conversation_manager", None)
        self.policies = agent_registry_for(core)
        self.engine = getattr(core, "engine", None)
        self._validate_fresh_identity()
        conversations = getattr(self.manager, "agent_sessions", None)
        self.parent_conv = (
            conversations.get(parent) if isinstance(conversations, dict) else None
        )
        session = getattr(self.parent_conv, "session", None)
        self.metadata = getattr(session, "metadata", None)
        if isinstance(self.metadata, dict):
            self.profiles = deepcopy(self.metadata.get("agent_profiles"))
            self.had_profiles = "agent_profiles" in self.metadata
        self.messages = getattr(session, "messages", None)
        self.message_count = (
            len(self.messages) if isinstance(self.messages, list) else 0
        )

    def _validate_fresh_identity(self) -> None:
        if self.agent_id in {"default", self.parent}:
            raise ValueError("A child cannot replace its parent or the default agent")
        for owner, attr in (
            (self.manager, "agent_sessions"),
            (self.manager, "sub_agent_parent"),
            (self.engine, "agents"),
            (self.core, "_agent_api_clients"),
            (self.core, "_agent_model_overrides"),
            (self.core, "_agent_tool_defaults"),
        ):
            registry = getattr(owner, attr, None)
            if isinstance(registry, dict) and self.agent_id in registry:
                raise ValueError(f"Agent '{self.agent_id}' already exists")
        if self.policies is not None and self.policies.get(self.agent_id) is not None:
            raise ValueError(f"Agent '{self.agent_id}' already exists")
        workspace = getattr(self.manager, "workspace_path", None)
        if isinstance(workspace, (str, Path)):
            root = Path(workspace).resolve()
            for area in ("conversations", "agents"):
                target = root / area / self.agent_id
                if target.resolve() != target:
                    raise ValueError("Agent storage path cannot be redirected")

    def rollback(self) -> None:
        """Undo publication in reverse order without removing existing data."""
        if self.policies is not None:
            self.policies.unregister(self.agent_id)
        registrations = getattr(self.engine, "agents", None)
        if isinstance(registrations, dict) and self.agent_id in registrations:
            self.engine.unregister_agent(self.agent_id)
        for attr in (
            "_agent_api_clients",
            "_agent_model_overrides",
            "_agent_tool_defaults",
        ):
            registry = getattr(self.core, attr, None)
            if isinstance(registry, dict):
                registry.pop(self.agent_id, None)
        try:
            if not self.share_session:
                discard_fresh_session(self.manager, self.agent_id)
        finally:
            remove = getattr(self.manager, "remove_agent", None)
            if callable(remove):
                remove(self.agent_id)
        modified = False
        if self.share_session and isinstance(self.metadata, dict):
            if self.had_profiles:
                self.metadata["agent_profiles"] = self.profiles
            else:
                self.metadata.pop("agent_profiles", None)
            modified = True
        if isinstance(self.messages, list):
            for index in reversed(range(self.message_count, len(self.messages))):
                note = getattr(self.messages[index], "metadata", None)
                if isinstance(note, dict) and (
                    note.get("type") == "cw_clamp_notice"
                    and note.get("sub_agent") == self.agent_id
                ):
                    del self.messages[index]
                    modified = True
        if modified:
            self.parent_conv._modified = True
            if self.parent_conv.save() is False:
                raise OSError(
                    "Failed to restore parent session after admission failure"
                )
