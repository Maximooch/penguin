"""Expose skill text only to the caller's already selected conversation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.engine_runtime.errors import ConversationScopeError
from penguin.system.execution_context import get_current_execution_context
from penguin.system.session_paths import is_session_id

if TYPE_CHECKING:
    from penguin.skills.manager import SkillManager
    from penguin.system.state import Session

__all__ = ["SkillTools"]

_MISMATCH = json.dumps({"status": "error", "error": "skill_session_mismatch"})


@dataclass(frozen=True)
class _Target:
    session_id: str
    conversation: Any
    session: Session | None

    def missing(self) -> set[str]:
        selection = getattr(self.conversation, "skill_selection", None)
        if selection is None or self.session is None:
            return set()
        return selection.missing(self.session)


class SkillTools:
    """Adapter exposing SkillManager operations as Penguin tools."""

    def __init__(self, manager: SkillManager, *, conversation_manager: Any = None):
        self.manager = manager
        self.conversation_manager = conversation_manager

    def _target(self, requested: str | None) -> _Target:
        from penguin.engine_runtime.context import selected_conversation

        context = get_current_execution_context()
        conversation = selected_conversation(self.conversation_manager)
        session = getattr(conversation, "session", None)
        current = getattr(session, "id", None)
        bound = context and (context.session_id or context.conversation_id)
        if requested is not None and not is_session_id(requested):
            raise ConversationScopeError()
        sid = requested or bound or current or "default"
        if (
            not is_session_id(sid)
            or (context and context.session_id and context.session_id != sid)
            or (context and context.conversation_id and context.conversation_id != sid)
            or (session is not None and current != sid)
        ):
            raise ConversationScopeError()
        return _Target(sid, conversation, session)

    def _apply(
        self,
        target: _Target,
        name: str,
        content: str | None,
        *,
        load: bool = True,
    ) -> str | None:
        # Recheck after rendering resources. A replacement can reuse the same ID.
        current = self._target(target.session_id)
        writer = getattr(target.conversation, "set_skill_context", None)
        if (
            current.conversation is not target.conversation
            or current.session is not target.session
            or self.manager.get(name) is None
        ):
            raise ConversationScopeError()
        if not load or target.session is None:
            return None
        if content is None and not target.session.messages:
            return "absent"
        if not callable(writer):
            raise ConversationScopeError()
        try:
            return writer(target.session, name, content)
        except (KeyError, OSError, ValueError) as exc:
            raise ConversationScopeError() from exc

    def list_skills(
        self,
        refresh: bool = False,
        session_id: str | None = None,
    ) -> str:
        try:
            target = self._target(session_id)
        except ConversationScopeError:
            return _MISMATCH
        if refresh:
            self.manager.refresh()
        active = set(self.manager.active_names(target.session_id))
        payload = self.manager.list_payload()
        missing = target.missing() & {item["name"] for item in payload["skills"]}
        payload["active"] = sorted(active)
        payload["skills"] = [
            {
                **item,
                "active": item["name"] in active,
                "needs_reactivation": item["name"] in missing,
            }
            for item in payload["skills"]
        ]
        if missing:
            payload["needs_reactivation"] = sorted(missing)
            payload["hint"] = (
                "These instructions were omitted from the latest model context. "
                "Call activate_skill with the name again if still relevant."
            )
        return json.dumps(payload, indent=2)

    def activate_skill(
        self,
        name: str,
        session_id: str | None = None,
        load_into_context: bool = True,
    ) -> str:
        try:
            target = self._target(session_id)
            result = self.manager.activate(
                name,
                session_id=target.session_id,
                load_context=lambda text: self._apply(
                    target, name, text, load=load_into_context
                ),
            )
        except ConversationScopeError:
            return _MISMATCH
        return json.dumps(result, indent=2)

    def deactivate_skill(self, name: str, session_id: str | None = None) -> str:
        try:
            target = self._target(session_id)
            result = self.manager.deactivate(
                name,
                session_id=target.session_id,
                remove_context=lambda: self._apply(target, name, None),
            )
        except ConversationScopeError:
            return _MISMATCH
        return json.dumps(result, indent=2)
