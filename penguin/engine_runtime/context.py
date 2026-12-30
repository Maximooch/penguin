"""Bind each Engine request to its own conversation and execution identity."""

from __future__ import annotations

import copy
import json
import logging
import os
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from penguin.engine_runtime.errors import ConversationScopeError
from penguin.engine_runtime.state import (
    _CURRENT_ENGINE_RUN_STATE,
    EngineRunState,
    LoopState,
)
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.state import MessageCategory

if TYPE_CHECKING:
    from contextvars import Token
    from datetime import datetime

    from penguin.system.conversation_manager import ConversationManager

__all__ = ["ContextEngineFacade", "selected_conversation"]

logger = logging.getLogger("penguin.engine")


def selected_conversation(manager: Any) -> Any:
    """Find an existing request view without loading or selecting another agent."""
    state = _CURRENT_ENGINE_RUN_STATE.get()
    context = get_current_execution_context()
    agent = context.agent_id if context is not None else None
    if state is not None:
        if state.closed or (agent and agent != state.current_agent_id):
            raise ConversationScopeError()
        agent = state.current_agent_id
        if agent:
            view = state.scoped_conversation_managers.get((id(manager), agent))
            if view is None:
                raise ConversationScopeError()
            if isinstance(view, _ScopedConversationManager):
                view._require_writable()
            return view.conversation
    sessions = getattr(manager, "agent_sessions", None)
    if agent and isinstance(sessions, dict):
        if agent not in sessions:
            raise ConversationScopeError()
        return sessions[agent]
    return getattr(manager, "conversation", None)


def _empty_truncations() -> dict[str, Any]:
    """Return an empty truncation payload matching API telemetry shape."""

    return {
        "total_truncations": 0,
        "messages_removed": 0,
        "tokens_freed": 0,
        "by_category": {},
        "recent_events": [],
    }


def _truncations_from_tracker(tracker: Any) -> dict[str, Any]:
    """Normalize a context-window truncation tracker for telemetry."""

    if tracker is None:
        return _empty_truncations()

    by_category: dict[str, int] = {}
    for category in MessageCategory:
        try:
            by_category[category.name] = int(tracker.get_category_truncations(category))
        except Exception as exc:
            logger.debug(
                "failed to get_category_truncations for %s: %s",
                category,
                exc,
                exc_info=True,
            )
            by_category[category.name] = 0

    recent_events = []
    try:
        events = tracker.get_recent_events(limit=5)
    except Exception as exc:
        logger.debug("failed to get_recent_events: %s", exc, exc_info=True)
        events = []
    for event in events:
        try:
            category = getattr(event, "category", None)
            recent_events.append(
                {
                    "category": category.name
                    if hasattr(category, "name")
                    else str(category),
                    "messages_removed": int(getattr(event, "messages_removed", 0) or 0),
                    "tokens_freed": int(getattr(event, "tokens_freed", 0) or 0),
                    "timestamp": getattr(event, "timestamp", ""),
                }
            )
        except Exception as exc:
            logger.debug(
                "failed to normalize truncation event: %s",
                exc,
                exc_info=True,
            )

    return {
        "total_truncations": int(getattr(tracker, "session_total_truncations", 0) or 0),
        "messages_removed": int(
            getattr(tracker, "session_total_messages_removed", 0) or 0
        ),
        "tokens_freed": int(getattr(tracker, "session_total_tokens_freed", 0) or 0),
        "by_category": by_category,
        "recent_events": recent_events,
    }


def _usage_from_context_window(context_window: Any) -> dict[str, Any]:
    """Return standardized usage telemetry for one context window."""

    cw_usage = context_window.get_token_usage()
    categories: dict[str, int] = {}
    for category in MessageCategory:
        try:
            categories[category.name] = int(context_window.get_usage(category) or 0)
        except Exception:
            categories[category.name] = 0

    max_tokens = int(
        cw_usage.get("max", getattr(context_window, "max_context_window_tokens", 0))
        or 0
    )
    current_total_tokens = int(cw_usage.get("total", 0) or 0)
    available_tokens = int(
        cw_usage.get("available", getattr(context_window, "available_tokens", 0)) or 0
    )

    return {
        "current_total_tokens": current_total_tokens,
        "max_tokens": max_tokens,
        "max_context_window_tokens": max_tokens,
        "available_tokens": available_tokens,
        "percentage": cw_usage.get("usage_percentage", 0),
        "request_overhead": int(cw_usage.get("request_overhead", 0) or 0),
        "categories": categories,
        "truncations": _truncations_from_tracker(
            getattr(context_window, "truncation_tracker", None)
        ),
    }


def _usage_from_session_messages(
    session: Any,
    max_context_window_tokens: int = 0,
) -> dict[str, Any]:
    """Build conservative usage telemetry directly from one session's messages."""

    categories: dict[str, int] = {category.name: 0 for category in MessageCategory}
    current_total_tokens = 0
    for message in getattr(session, "messages", []) or []:
        token_count = int(getattr(message, "tokens", 0) or 0)
        current_total_tokens += token_count
        category = getattr(message, "category", None)
        category_name = category.name if hasattr(category, "name") else str(category)
        categories[category_name] = categories.get(category_name, 0) + token_count

    max_tokens = int(max_context_window_tokens or 0)
    available_tokens = max(max_tokens - current_total_tokens, 0) if max_tokens else 0
    percentage = (current_total_tokens / max_tokens) * 100 if max_tokens else 0

    return {
        "current_total_tokens": current_total_tokens,
        "max_tokens": max_tokens,
        "max_context_window_tokens": max_tokens,
        "available_tokens": available_tokens,
        "percentage": percentage,
        "categories": categories,
        "truncations": _empty_truncations(),
    }


def _context_previews_enabled() -> bool:
    """Return whether normal trace logs may include message previews."""

    value = os.getenv("PENGUIN_LOG_CONTEXT_PREVIEWS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _trace_log_info(message: str, *args: Any) -> None:
    """Mirror engine trace logs to uvicorn for live server debugging."""
    logger.info(message, *args)
    uvicorn_logger = logging.getLogger("uvicorn.error")
    if uvicorn_logger is not logger:
        uvicorn_logger.info(message, *args)


class _ScopedConversationManager:
    """Agent-scoped ConversationManager view without mutating global pointers."""

    def __init__(self, base_manager: ConversationManager, agent_id: str) -> None:
        self._base_manager = base_manager
        self._agent_id = agent_id
        self._request_window = None
        self.core = getattr(base_manager, "core", None)
        try:
            select = getattr(base_manager, "get_agent_conversation", None)
            if callable(select):
                conversation = select(agent_id, create_if_missing=True)
                if conversation is None:
                    raise ConversationScopeError()
            else:
                conversation = getattr(base_manager, "conversation", None)
            self._replay_owner = conversation
            self._conversation = self._clone_conversation(conversation)
            self._require_writable()
        except ConversationScopeError:
            raise
        except Exception as error:
            # Custom managers can fail during selection, copying or binding.
            # Never give a request the mutable base manager in their place.
            raise ConversationScopeError() from error

    def _require_writable(self) -> None:
        """Check the bound owner again after a preload or a concurrent switch."""
        store = getattr(self._conversation, "session_manager", None)
        if callable(getattr(type(store), "require_writable_session", None)):
            try:
                store.require_writable_session(self._conversation.session)
            except Exception as error:
                raise ConversationScopeError() from error

    @staticmethod
    def _copy_view(value: Any) -> Any:
        """Reject copy protocols that preserve the mutable object's identity."""
        cloned = copy.copy(value)
        if cloned is None or cloned is value:
            raise ConversationScopeError()
        return cloned

    def _clone_conversation(self, conversation: Any) -> Any:
        if conversation is None:
            return None
        cloned = self._copy_view(conversation)
        session = getattr(conversation, "session", None)
        if session is None:
            return cloned

        # Clone the selected view, preserving the store's one writable object
        # per session. Stream commits, tool results and saves must all observe
        # the same transcript. A later load still only switches this view.
        store = getattr(conversation, "session_manager", None)
        if callable(getattr(type(store), "session_for_request", None)):
            bound = store.session_for_request(session)
            if bound is None or getattr(bound, "id", None) != getattr(
                session, "id", None
            ):
                raise ConversationScopeError()
        else:
            bound = self._copy_session(session)
        cloned.session = bound
        if cloned.session is not bound:
            raise ConversationScopeError()
        return cloned

    def _copy_session(self, session: Any) -> Any:
        """Isolate mutable collections on managers without a SessionManager."""
        cloned_session = self._copy_view(session)
        if isinstance(getattr(session, "messages", None), list):
            cloned_session.messages = list(session.messages)
        if isinstance(getattr(session, "metadata", None), dict):
            cloned_session.metadata = dict(session.metadata)
        if isinstance(getattr(session, "llm_request_lifecycles", None), list):
            cloned_session.llm_request_lifecycles = [
                dict(record) if isinstance(record, dict) else record
                for record in session.llm_request_lifecycles
            ]
        if isinstance(getattr(session, "tool_call_records", None), list):
            cloned_session.tool_call_records = [
                dict(record) if isinstance(record, dict) else record
                for record in session.tool_call_records
            ]
        if isinstance(getattr(session, "tool_result_records", None), list):
            cloned_session.tool_result_records = [
                dict(record) if isinstance(record, dict) else record
                for record in session.tool_result_records
            ]
        return cloned_session

    @property
    def conversation(self) -> Any:
        return self._conversation

    def save(self) -> bool:
        if self._conversation is not None and hasattr(self._conversation, "save"):
            return bool(self._conversation.save())
        if hasattr(self._base_manager, "save"):
            return bool(self._base_manager.save())
        return False

    def add_action_result(
        self,
        action_type: str,
        result: str,
        status: str = "completed",
        *,
        tool_call_id: str | None = None,
        tool_arguments: str | None = None,
    ) -> Any:
        if self._conversation is not None and hasattr(
            self._conversation, "add_action_result"
        ):
            return self._conversation.add_action_result(
                action_type,
                result,
                status,
                tool_call_id=tool_call_id,
                tool_arguments=tool_arguments,
            )
        return self._base_manager.add_action_result(
            action_type,
            result,
            status,
            tool_call_id=tool_call_id,
            tool_arguments=tool_arguments,
        )

    def get_current_session(self) -> Any:
        session = getattr(self._conversation, "session", None)
        if session is not None:
            return session
        if hasattr(self._base_manager, "get_current_session"):
            return self._base_manager.get_current_session()
        return None

    def get_current_context_window(self) -> Any:
        if self._request_window is not None:
            return self._request_window
        try:
            windows = getattr(self._base_manager, "agent_context_windows", None)
            if isinstance(windows, dict):
                scoped = windows.get(self._agent_id)
                if scoped is not None:
                    return scoped
        except Exception:
            pass
        if hasattr(self._base_manager, "get_current_context_window"):
            return self._base_manager.get_current_context_window()
        return getattr(self._base_manager, "context_window", None)

    def get_token_usage(self) -> dict[str, Any]:
        """Return token usage for this scoped conversation, not the base manager."""

        if self._request_window is not None:
            return _usage_from_context_window(self._request_window)
        conversation = self._conversation
        session = getattr(conversation, "session", None)
        context_window = getattr(conversation, "context_window", None)
        if context_window is None:
            try:
                windows = getattr(self._base_manager, "agent_context_windows", None)
                if isinstance(windows, dict):
                    context_window = windows.get(self._agent_id)
            except Exception:
                context_window = None

        if context_window is not None:
            return _usage_from_context_window(context_window)

        base_window = getattr(self._base_manager, "context_window", None)
        max_tokens = int(getattr(base_window, "max_context_window_tokens", 0) or 0)
        return _usage_from_session_messages(session, max_tokens)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base_manager, name)


class ContextEngineFacade:
    """Own request-scoped views and trace them without changing shared pointers."""

    @staticmethod
    def _trace_preview(value: Any, limit: int = 120) -> str:
        text = str(value or "")
        text = text.replace("\n", "\\n")
        if len(text) <= limit:
            return text
        return text[: max(limit - 3, 0)] + "..."

    def _trace_request_fields(self) -> tuple[str, str]:
        execution_context = get_current_execution_context()
        request_id = (
            execution_context.request_id
            if execution_context and execution_context.request_id
            else "unknown"
        )
        session_id = (
            execution_context.session_id
            if execution_context and execution_context.session_id
            else (
                execution_context.conversation_id
                if execution_context and execution_context.conversation_id
                else ""
            )
        )
        return request_id, session_id

    @staticmethod
    def _conversation_session(cm: Any) -> Any:
        try:
            session = (
                cm.get_current_session() if hasattr(cm, "get_current_session") else None
            )
        except Exception:
            session = None
        if session is None:
            session = getattr(getattr(cm, "conversation", None), "session", None)
        return session

    @classmethod
    def _conversation_session_id(cls, cm: Any) -> str | None:
        session = cls._conversation_session(cm)
        return getattr(session, "id", None) if session is not None else None

    @staticmethod
    def _content_size(value: Any) -> int:
        """Return content size in characters for diagnostics."""

        if isinstance(value, str):
            return len(value)
        try:
            return len(json.dumps(value, default=str))
        except Exception:
            return len(str(value))

    def _log_context_snapshot(
        self,
        cm: ConversationManager,
        messages: list[dict[str, Any]],
        *,
        request_id: str,
        session_id: str,
        agent_id: str | None,
    ) -> None:
        """Log a compact context payload snapshot before provider construction."""

        include_previews = _context_previews_enabled()
        role_counts: dict[str, int] = {}
        total_chars = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "unknown")
            role_counts[role] = role_counts.get(role, 0) + 1
            total_chars += self._content_size(message.get("content", ""))

        session_messages = []
        try:
            session = (
                cm.get_current_session() if hasattr(cm, "get_current_session") else None
            )
            session_messages = list(getattr(session, "messages", []) or [])
        except Exception:
            session_messages = []

        category_tokens: dict[str, int] = {}
        largest_messages: list[dict[str, Any]] = []
        session_tokens = 0
        for message in session_messages:
            category = getattr(message, "category", None)
            category_name = getattr(category, "name", str(category or "UNKNOWN"))
            tokens = int(getattr(message, "tokens", 0) or 0)
            chars = self._content_size(getattr(message, "content", ""))
            session_tokens += tokens
            category_tokens[category_name] = (
                category_tokens.get(category_name, 0) + tokens
            )
            largest_messages.append(
                {
                    "id": getattr(message, "id", ""),
                    "role": getattr(message, "role", ""),
                    "category": category_name,
                    "tokens": tokens,
                    "chars": chars,
                }
            )
            if include_previews:
                largest_messages[-1]["preview"] = self._trace_preview(
                    getattr(message, "content", "")
                )
        largest_messages.sort(key=lambda item: item["tokens"], reverse=True)
        largest_payload = largest_messages[:5]

        _trace_log_info(
            "engine.context.snapshot request=%s session=%s agent=%s "
            "formatted_messages=%s roles=%s total_chars=%s approx_tokens=%s "
            "session_messages=%s session_tokens=%s category_tokens=%s "
            "largest=%s previews=%s",
            request_id,
            session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            len(messages),
            role_counts,
            total_chars,
            total_chars // 4,
            len(session_messages),
            session_tokens,
            category_tokens,
            largest_payload,
            include_previews,
        )

    def _get_loop_state(self) -> LoopState:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            return run_state.loop_state
        return self._default_run_state.loop_state

    def _get_runtime_api_client(self) -> Any:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None and run_state.api_client is not None:
            return run_state.api_client
        return self.api_client

    def _get_runtime_model_config(self) -> Any:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None and run_state.model_config is not None:
            return run_state.model_config
        return getattr(self, "model_config", None)

    @property
    def current_agent_id(self) -> str | None:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            return run_state.current_agent_id
        return self._default_run_state.current_agent_id

    @current_agent_id.setter
    def current_agent_id(self, value: str | None) -> None:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            run_state.current_agent_id = value
            return
        self._default_run_state.current_agent_id = value

    @property
    def current_iteration(self) -> int:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            return run_state.current_iteration
        return self._default_run_state.current_iteration

    @current_iteration.setter
    def current_iteration(self, value: int) -> None:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            run_state.current_iteration = value
            return
        self._default_run_state.current_iteration = value

    @property
    def start_time(self) -> datetime:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            return run_state.start_time
        return self._default_run_state.start_time

    @start_time.setter
    def start_time(self, value: datetime) -> None:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            run_state.start_time = value
            return
        self._default_run_state.start_time = value

    @contextmanager
    def _run_state_scope(
        self,
        agent_id: str | None,
        api_client: Any | None = None,
        model_config: Any | None = None,
    ) -> Any:
        """Keep the run and its tool authority scoped to the current request."""
        state = EngineRunState(
            current_agent_id=agent_id,
            api_client=api_client,
            model_config=model_config,
        )
        token: Token[EngineRunState | None] = _CURRENT_ENGINE_RUN_STATE.set(state)
        try:
            context = get_current_execution_context()
            if agent_id and (not context or not context.agent_id):
                scoped = replace(context or ExecutionContext(), agent_id=agent_id)
                with execution_context_scope(scoped):
                    yield _CURRENT_ENGINE_RUN_STATE.get()
            else:
                yield _CURRENT_ENGINE_RUN_STATE.get()
        finally:
            # Child tasks inherit a reference to the run. Resetting only the
            # parent ContextVar cannot revoke a late task's access to its view.
            state.closed = True
            _CURRENT_ENGINE_RUN_STATE.reset(token)

    def _get_scoped_conversation_manager(
        self,
        base_manager: ConversationManager,
        agent_id: str,
    ) -> Any:
        """Return a request-scoped conversation view reused within the same run."""
        request_id, session_id = self._trace_request_fields()
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is None:
            scoped = _ScopedConversationManager(base_manager, agent_id)
            _trace_log_info(
                "engine.scope.create request=%s session=%s agent=%s cache=none "
                "base_cm=%s scoped_cm=%s scoped_session=%s",
                request_id,
                session_id or "unknown",
                agent_id,
                hex(id(base_manager)),
                hex(id(scoped)),
                self._conversation_session_id(scoped) or "unknown",
            )
            return scoped

        key = (id(base_manager), agent_id)
        cached = run_state.scoped_conversation_managers.get(key)
        if cached is not None:
            if isinstance(cached, _ScopedConversationManager):
                cached._require_writable()
            _trace_log_info(
                "engine.scope.reuse request=%s session=%s agent=%s cache=%s "
                "base_cm=%s scoped_cm=%s scoped_session=%s",
                request_id,
                session_id or "unknown",
                agent_id,
                len(run_state.scoped_conversation_managers),
                hex(id(base_manager)),
                hex(id(cached)),
                self._conversation_session_id(cached) or "unknown",
            )
            return cached

        pending_key = (request_id, agent_id)
        pending = self._pending_scoped_conversation_managers.pop(pending_key, None)
        if pending is not None:
            if pending is base_manager:
                raise ConversationScopeError()
            if isinstance(pending, _ScopedConversationManager):
                if (
                    pending._agent_id != agent_id
                    or pending._base_manager is not base_manager
                ):
                    raise ConversationScopeError()
                pending._require_writable()
            run_state.scoped_conversation_managers[key] = pending
            _trace_log_info(
                "engine.scope.adopt request=%s session=%s agent=%s cache=%s "
                "base_cm=%s scoped_cm=%s scoped_session=%s",
                request_id,
                session_id or "unknown",
                agent_id,
                len(run_state.scoped_conversation_managers),
                hex(id(base_manager)),
                hex(id(pending)),
                self._conversation_session_id(pending) or "unknown",
            )
            return pending

        scoped = _ScopedConversationManager(base_manager, agent_id)
        run_state.scoped_conversation_managers[key] = scoped
        _trace_log_info(
            "engine.scope.create request=%s session=%s agent=%s cache=%s base_cm=%s "
            "scoped_cm=%s scoped_session=%s",
            request_id,
            session_id or "unknown",
            agent_id,
            len(run_state.scoped_conversation_managers),
            hex(id(base_manager)),
            hex(id(scoped)),
            self._conversation_session_id(scoped) or "unknown",
        )
        return scoped

    def prime_scoped_conversation_manager(
        self,
        agent_id: str,
        conversation_manager: Any,
    ) -> None:
        """Prime the next request-local engine run with a preloaded scoped manager."""
        execution_context = get_current_execution_context()
        request_id = (
            execution_context.request_id
            if execution_context and execution_context.request_id
            else None
        )
        if not request_id:
            return
        self._pending_scoped_conversation_managers[(request_id, agent_id)] = (
            conversation_manager
        )
        _trace_log_info(
            "engine.scope.prime request=%s session=%s agent=%s scoped_cm=%s "
            "scoped_session=%s",
            request_id,
            execution_context.session_id if execution_context else "unknown",
            agent_id,
            hex(id(conversation_manager)),
            self._conversation_session_id(conversation_manager) or "unknown",
        )
