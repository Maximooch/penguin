from __future__ import annotations

"""Engine – high‑level coordination layer for Penguin.

The Engine owns the reasoning loop (single‑turn and multi‑step), delegates
LLM calls to ``APIClient`` and tool execution to ``ActionExecutor``, and
maintains light run‑time state (start‑time, iteration counter, active
stop‑conditions).  It receives pre‑constructed managers from PenguinCore so it
remains test‑friendly and avoids hidden globals.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
import uuid
import asyncio
import copy
from contextlib import contextmanager
from contextvars import ContextVar, Token
from pathlib import Path
from penguin.constants import UI_ASYNC_SLEEP_SECONDS
import re
import time

# Removed unused: import multiprocessing as mp
from typing import (
    Any,
    Awaitable,
    Callable,
    Coroutine,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)
from penguin.utils.errors import LLMEmptyResponseError

from penguin.system.conversation_manager import ConversationManager  # type: ignore
from penguin.utils.parser import (  # type: ignore
    ActionExecutor,
    ActionType,
    CodeActAction,
    parse_action,
)
from penguin.system.state import MessageCategory  # type: ignore
from penguin.llm.api_client import APIClient  # type: ignore
from penguin.llm.contracts import FinishReason, LLMProviderError
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_packet import build_context_packet
from penguin.tools.output_artifacts import artifact_directory
from penguin.system.request_prefix import RequestPrefix
from penguin.llm.openai_continuation import Continuation
from penguin.llm.openai_spending import Spending
from penguin.llm.codex_routing import CodexRouting, CURRENT_CODEX_ROUTING
from penguin.llm.openrouter_reasoning import OpenRouterReplay
from penguin.llm.provider_events import (
    emit_provider_event,
    failure_result,
    is_identifier_only_reply,
    retry_properties,
)
from penguin.llm.provider_transform import native_tool_format
from penguin.llm.retry import ProviderRetryPolicy, RetryNotice
from penguin.llm.runtime import (
    EagerReadDispatcher,
    build_empty_response_diagnostics as build_llm_empty_response_diagnostics,
    build_reasoning_fallback_note,
    call_with_retry as call_llm_with_retry,
    eager_tool_calls_enabled,
    execute_pending_tool_calls,
    handler_has_pending_tool_call,
    prepare_responses_tool_kwargs,
)
from penguin.tools import ToolManager  # type: ignore
from penguin.core_runtime.process_notifications import process_session_scope
from penguin.core_runtime.process_streaming import stream_callback_scope
from penguin.core_runtime.stream_scope import StreamScope, resolve_stream_scope
from penguin.tools.inspection_progress import (
    InspectionProgress,
    allow_repeated_verification,
)
from penguin.tools.process_wait import ProcessWaitGuard
from penguin.llm.tool_delivery import (
    DELIVERY_STALL_NOTES,
    ToolDeliveries,
    delivery_problem,
)
from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.executor import ensure_child_slot
from penguin.multi.mailbox import AgentMailbox
from penguin.tools.runtime import (
    DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS,
    ToolLoopIdentity,
    ToolCall,
    ToolExecutionPolicy,
    ToolResult,
    execute_tool_calls_ordered,
    image_artifacts_from_action_result,
    legacy_action_result_from_tool_result,
    tool_call_with_schedule_metadata,
    tool_call_record_from_tool_call,
    tool_calls_from_codeact_actions,
    tool_result_record_from_tool_result,
    tool_results_loop_identity,
)
from penguin.config import TASK_COMPLETION_PHRASE  # Add this import
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)

import logging

# MessageBus for inter-agent communication (optional import)
try:
    from penguin.system.message_bus import MessageBus, ProtocolMessage
except ImportError:
    MessageBus = None  # type: ignore
    ProtocolMessage = None  # type: ignore

logger = logging.getLogger(__name__)

# Turns that may end at the provider's output limit since the last ordinary
# turn before a run without an iteration cap gives up on continuing.
MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS = 8

# Repair turns for broken tool syntax allowed since the last ordinary turn.
MAX_MALFORMED_ACTION_REPAIRS = 3

_OUTPUT_BOUNDARY_CONTINUATION = (
    "The previous assistant output reached a per-call output boundary. "
    "Continue exactly where it stopped without repeating any prior text."
)


def _empty_truncations() -> Dict[str, Any]:
    """Return an empty truncation payload matching API telemetry shape."""

    return {
        "total_truncations": 0,
        "messages_removed": 0,
        "tokens_freed": 0,
        "by_category": {},
        "recent_events": [],
    }


def _truncations_from_tracker(tracker: Any) -> Dict[str, Any]:
    """Normalize a context-window truncation tracker for telemetry."""

    if tracker is None:
        return _empty_truncations()

    by_category: Dict[str, int] = {}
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


def _usage_from_context_window(context_window: Any) -> Dict[str, Any]:
    """Return standardized usage telemetry for one context window."""

    cw_usage = context_window.get_token_usage()
    categories: Dict[str, int] = {}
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
) -> Dict[str, Any]:
    """Build conservative usage telemetry directly from one session's messages."""

    categories: Dict[str, int] = {category.name: 0 for category in MessageCategory}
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


_ACTION_TAG_NAME_PATTERN = "|".join(action_type.value for action_type in ActionType)

# ---------------------------------------------------------------------------
# Settings & Stop‑conditions
# ---------------------------------------------------------------------------


@dataclass
class ResourceSnapshot:
    """Represents resource usage at a point in time."""

    tokens_prompt: int = 0
    tokens_completion: int = 0
    wall_clock_sec: float = 0.0
    # Future: cpu_sec, mem_mb, network_kb, docker_exit_code, …


@dataclass
class LoopConfig:
    """Configuration for _iteration_loop() to handle both run_response and run_task modes.

    This dataclass captures the differences between the two modes, allowing
    a single loop implementation to serve both entry points.
    """

    # Mode identifier for logging
    mode: str  # "response" or "task"

    # Termination signal - which action name triggers explicit completion
    termination_action: str  # "finish_response" or "finish_task"

    # Termination phrases for non-action completion hints when applicable
    completion_phrases: Optional[List[str]] = None

    # Streaming configuration
    streaming: bool = True
    stream_callback: Optional[Callable[[str], None]] = None

    # Whether to reset/finalize streaming state between iterations
    manage_streaming_state: bool = False

    # How to save conversation (sync vs async)
    async_save: bool = False

    # Event publishing configuration
    enable_events: bool = False
    task_metadata: Optional[Dict[str, Any]] = None

    # Message callback for tool results (run_task mode)
    message_callback: Optional[Callable[..., Awaitable[None]]] = None

    # Status when the model ends the run without an explicit finish signal
    default_completion_status: str = "completed"

    # Optional billed-token ceiling for this loop invocation.
    token_budget: Optional[int] = None


@dataclass
class LoopState:
    """Consolidated state for iteration loops (run_response, run_task).

    This dataclass replaces scattered dynamic attributes that were
    created on-demand with `if not hasattr(self, '_xxx')` patterns.
    Now all state is initialized upfront and reset per-run.
    """

    # Empty/trivial response tracking
    stall_recovery_attempted: bool = False
    empty_response_count: int = 0

    # Response repetition detection
    last_response_hash: Optional[int] = None
    repeat_count: int = 0

    # Empty tool-only iteration tracking
    process_wait_guard: ProcessWaitGuard = field(default_factory=ProcessWaitGuard)
    inspections: InspectionProgress = field(default_factory=InspectionProgress)
    advise_inspection: bool = False
    empty_tool_only_count: int = 0
    last_tool_only_signature: Optional[str] = None
    last_tool_only_summary: str = ""
    repeated_tool_only_count: int = 0

    # Recovery turns since the last ordinary turn
    output_continuation_count: int = 0
    malformed_repair_count: int = 0

    def reset(self) -> None:
        """Reset state for a new run."""
        self.output_continuation_count = 0
        self.malformed_repair_count = 0
        self.stall_recovery_attempted = False
        self.empty_response_count = 0
        self.last_response_hash = None
        self.repeat_count = 0
        self.process_wait_guard.progress.clear()
        self.inspections.clear()
        self.advise_inspection = False
        self.empty_tool_only_count = 0
        self.last_tool_only_signature = None
        self.last_tool_only_summary = ""
        self.repeated_tool_only_count = 0

    def check_repeated(self, response: str, tool_fingerprint: str = "") -> bool:
        """Check if response is repeated, return True if should break.

        Returns True if this response has been seen >= 2 times consecutively.
        """
        response_signature = hash((response or "", tool_fingerprint))
        if response_signature == self.last_response_hash:
            self.repeat_count += 1
            if self.repeat_count >= 2:
                return True
        else:
            self.repeat_count = 0
        self.last_response_hash = response_signature
        return False

    def check_trivial(self, response: str, threshold: int = 10) -> Tuple[bool, bool]:
        """Check if response is trivial, return (is_trivial, should_break).

        Returns:
            Tuple of (is_empty_or_trivial, should_break_after_3)
        """
        stripped_response = (response or "").strip()
        is_empty_or_trivial = (
            not stripped_response or len(stripped_response) < threshold
        )

        if is_empty_or_trivial:
            self.empty_response_count += 1
            should_break = self.empty_response_count >= 3
        else:
            self.empty_response_count = 0
            should_break = False

        return is_empty_or_trivial, should_break

    def check_empty_tool_only(
        self,
        response: str,
        iteration_results: List[Dict[str, Any]],
        *,
        placeholder: str = "[Empty response from model]",
        repeat_threshold: int = 3,
        identity: ToolLoopIdentity | None = None,
    ) -> Tuple[bool, Optional[str]]:
        """Track empty tool-only iterations and detect pathological loops."""
        stripped_response = (response or "").strip()
        is_empty_tool_only = bool(iteration_results) and (
            not stripped_response or stripped_response == placeholder
        )

        if not is_empty_tool_only:
            self.empty_tool_only_count = 0
            self.last_tool_only_signature = None
            self.last_tool_only_summary = ""
            self.repeated_tool_only_count = 0
            return False, None

        wait_decision = self.process_wait_guard.check(iteration_results)
        if wait_decision is not None:
            self.last_tool_only_signature = None
            self.repeated_tool_only_count = 0
            self.last_tool_only_summary = tool_results_loop_identity(
                iteration_results
            ).summary
            return wait_decision

        self.empty_tool_only_count += 1
        identity = identity or tool_results_loop_identity(iteration_results)
        if allow_repeated_verification(identity):
            self.last_tool_only_signature = None
            self.repeated_tool_only_count = 0
            return False, None
        signature = identity.fingerprint
        self.last_tool_only_summary = identity.summary

        if signature == self.last_tool_only_signature:
            self.repeated_tool_only_count += 1
        else:
            self.last_tool_only_signature = signature
            self.repeated_tool_only_count = 1

        if self.repeated_tool_only_count >= repeat_threshold:
            return True, "repeated_empty_tool_only_iterations"

        return False, None


_EMPTY_RESPONSE_PLACEHOLDER = "[Empty response from model]"
_TOOL_ONLY_STALL_NOTES = {
    **DELIVERY_STALL_NOTES,
    "process_wait_budget_exhausted": (
        "The process is still running but produced no new output within the "
        "waiting budget. Its process_id remains available for polling or stopping."
    ),
    "repeated_empty_tool_only_iterations": (
        "Stopping because empty tool-only turns repeated the same tool result "
        "identity; this is probably a stale loop rather than forward progress."
    ),
}

_VALID_TASK_FINISH_STATUSES = frozenset({"done", "partial", "blocked"})
_LEGACY_TASK_FINISH_STATUS_PATTERN = re.compile(
    r"\[FINISH_STATUS:(done|partial|blocked)\]\s*$"
)
_USAGE_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)


def _accumulate_usage(
    cumulative: Dict[str, Any],
    current: Any,
) -> Dict[str, Any]:
    """Return normalized billed usage accumulated across provider turns."""
    if not isinstance(current, dict) or not current:
        return cumulative

    updated = dict(cumulative)
    for key in _USAGE_TOKEN_FIELDS:
        value = current.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        updated[key] = int(updated.get(key, 0) or 0) + max(int(value), 0)

    total_tokens = current.get("total_tokens")
    if isinstance(total_tokens, bool) or not isinstance(total_tokens, (int, float)):
        total_tokens = sum(
            max(int(current.get(key, 0) or 0), 0)
            for key in ("input_tokens", "output_tokens", "reasoning_tokens")
            if isinstance(current.get(key), (int, float))
            and not isinstance(current.get(key), bool)
        )
    updated["total_tokens"] = int(updated.get("total_tokens", 0) or 0) + max(
        int(total_tokens),
        0,
    )

    cost = current.get("cost")
    if not isinstance(cost, bool) and isinstance(cost, (int, float)):
        updated["cost"] = float(updated.get("cost", 0.0) or 0.0) + max(
            float(cost),
            0.0,
        )
    return updated


@dataclass
class EngineSettings:
    """Immutable configuration for an Engine instance."""

    retry_attempts: int = 2
    backoff_seconds: float = 1.5
    streaming_default: bool = False
    token_budget_stop_enabled: bool = False
    wall_clock_stop_seconds: Optional[int] = None
    eager_tool_calls: bool = False


class StopCondition:
    """Base class for pluggable stop conditions."""

    async def should_stop(self, engine: "Engine") -> bool:  # noqa: F821
        raise NotImplementedError


# TODO: Look into how the mechanics of this work
# It would be redundant to stop something that happens to go over the budget
# when the context window manager is designed exactly to deal with this...
class TokenBudgetStop(StopCondition):
    async def should_stop(self, engine: "Engine") -> bool:
        # Use the active agent's conversation window if available
        cm = engine.get_conversation_manager()
        cw = None
        if cm:
            if hasattr(cm, "get_current_context_window"):
                try:
                    cw = cm.get_current_context_window()  # type: ignore[attr-defined]
                except Exception:
                    cw = getattr(cm, "context_window", None)
            else:
                cw = getattr(cm, "context_window", None)
        return cw.is_over_budget() if cw else False


class WallClockStop(StopCondition):
    def __init__(self, max_seconds: int):
        self.max_delta = timedelta(seconds=max_seconds)

    async def should_stop(self, engine: "Engine") -> bool:
        return datetime.utcnow() - engine.start_time >= self.max_delta


class ExternalCallbackStop(StopCondition):
    def __init__(self, coro: Callable[["Engine"], Coroutine[Any, Any, bool]]):
        self.coro = coro

    async def should_stop(self, engine: "Engine") -> bool:
        return await self.coro(engine)


# ---------------------------------------------------------------------------
# Engine core
# ---------------------------------------------------------------------------


@dataclass
class EngineAgent:
    """Registered agent runtime with its own conversation manager and optional
    component overrides.

    By default, agents inherit the Engine's shared `api_client`, `tool_manager`,
    and `action_executor` unless explicitly provided.
    """

    agent_id: str
    conversation_manager: ConversationManager
    settings: Optional[EngineSettings] = None
    api_client: Optional[APIClient] = None
    tool_manager: Optional[ToolManager] = None
    action_executor: Optional[ActionExecutor] = None


@dataclass
class EngineRunState:
    """Per-request run state for concurrent Engine usage."""

    current_agent_id: Optional[str] = None
    current_iteration: int = 0
    start_time: datetime = field(default_factory=datetime.utcnow)
    loop_state: LoopState = field(default_factory=LoopState)
    scoped_conversation_managers: Dict[tuple[int, str], Any] = field(
        default_factory=dict
    )
    api_client: Optional[Any] = None
    model_config: Optional[Any] = None
    provider_attempt_usage: Dict[str, Any] = field(default_factory=dict)
    stream_scope: StreamScope | None = None
    openai_spending: Optional[Spending] = None
    codex_routing: Dict[tuple[int, str, str], CodexRouting] = field(default_factory=dict)
    openrouter_replay: Dict[tuple[int, str, str, str], OpenRouterReplay] = field(
        default_factory=dict
    )
    context_epochs: Dict[tuple[int, str], ContextEpoch] = field(default_factory=dict)
    request_prefixes: Dict[tuple[int, str], RequestPrefix] = field(default_factory=dict)


_CURRENT_ENGINE_RUN_STATE: ContextVar[Optional[EngineRunState]] = ContextVar(
    "penguin_engine_run_state",
    default=None,
)


class _ScopedConversationManager:
    """Agent-scoped ConversationManager view without mutating global pointers."""

    def __init__(self, base_manager: ConversationManager, agent_id: str):
        self._base_manager = base_manager
        self._agent_id = agent_id
        self._request_window = None
        self.core = getattr(base_manager, "core", None)
        conversation = None
        if hasattr(base_manager, "get_agent_conversation"):
            conversation = base_manager.get_agent_conversation(
                agent_id, create_if_missing=True
            )
        if conversation is None:
            conversation = getattr(base_manager, "conversation", None)
        self._replay_owner = conversation
        self._conversation = self._clone_conversation(conversation)

    def _clone_conversation(self, conversation: Any) -> Any:
        if conversation is None:
            return None
        try:
            cloned = copy.copy(conversation)
        except Exception:
            return conversation

        session = getattr(conversation, "session", None)
        if session is None:
            return cloned

        # Clone the selected view, preserving the store's one writable object
        # per session. Stream commits, tool results and saves must all observe
        # the same transcript. A later load still only switches this view.
        store = getattr(conversation, "session_manager", None)
        if callable(getattr(type(store), "session_for_request", None)):
            cloned.session = store.session_for_request(session)
            return cloned

        try:
            cloned_session = copy.copy(session)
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
            cloned.session = cloned_session
        except Exception:
            return cloned
        return cloned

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
        tool_call_id: Optional[str] = None,
        tool_arguments: Optional[str] = None,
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

    def get_token_usage(self) -> Dict[str, Any]:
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


class Engine:
    """High‑level coordinator for reasoning / action loops."""

    def __init__(
        self,
        settings: EngineSettings,
        conversation_manager: ConversationManager,
        api_client: APIClient,
        tool_manager: ToolManager,
        action_executor: ActionExecutor,
        *,
        stop_conditions: Optional[Sequence[StopCondition]] = None,
    ) -> None:
        self.settings = settings
        # Shared components (agents can override per-agent)
        self.api_client = api_client
        self.tool_manager = tool_manager
        self.action_executor = action_executor
        self.stop_conditions: List[StopCondition] = list(stop_conditions or [])

        # Multi-agent registry and defaults
        self.agents: Dict[str, EngineAgent] = {}
        self._agent_mailbox = AgentMailbox()
        # Must be initialized before property-backed fields are assigned.
        self._default_run_state = EngineRunState()
        self.default_agent_id: str = "default"
        self.current_agent_id = None
        # Register a default agent backed by the provided ConversationManager
        self.register_agent(
            agent_id=self.default_agent_id, conversation_manager=conversation_manager
        )
        # Back-compat: keep attribute pointing at default agent's manager
        self.conversation_manager = conversation_manager

        # Inject default conditions based on settings
        if settings.token_budget_stop_enabled and not any(
            isinstance(s, TokenBudgetStop) for s in self.stop_conditions
        ):
            self.stop_conditions.append(TokenBudgetStop())
        if settings.wall_clock_stop_seconds and not any(
            isinstance(s, WallClockStop) for s in self.stop_conditions
        ):
            self.stop_conditions.append(WallClockStop(settings.wall_clock_stop_seconds))

        # Light run‑time state
        self._pending_scoped_conversation_managers: Dict[tuple[str, str], Any] = {}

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

    @staticmethod
    def _conversation_session_id(cm: Any) -> Optional[str]:
        session = Engine._conversation_session(cm)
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
        messages: List[Dict[str, Any]],
        *,
        request_id: str,
        session_id: str,
        agent_id: Optional[str],
    ) -> None:
        """Log a compact context payload snapshot before provider construction."""

        include_previews = _context_previews_enabled()
        role_counts: Dict[str, int] = {}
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

        category_tokens: Dict[str, int] = {}
        largest_messages: List[Dict[str, Any]] = []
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
    def current_agent_id(self) -> Optional[str]:
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None:
            return run_state.current_agent_id
        return self._default_run_state.current_agent_id

    @current_agent_id.setter
    def current_agent_id(self, value: Optional[str]) -> None:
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
        agent_id: Optional[str],
        api_client: Optional[Any] = None,
        model_config: Optional[Any] = None,
    ) -> Any:
        """Keep the run and its tool authority scoped to the current request."""
        token: Token[Optional[EngineRunState]] = _CURRENT_ENGINE_RUN_STATE.set(
            EngineRunState(
                current_agent_id=agent_id,
                api_client=api_client,
                model_config=model_config,
            )
        )
        try:
            context = get_current_execution_context()
            if agent_id and (not context or not context.agent_id):
                scoped = replace(context or ExecutionContext(), agent_id=agent_id)
                with execution_context_scope(scoped):
                    yield
            else:
                yield
        finally:
            _CURRENT_ENGINE_RUN_STATE.reset(token)

    # ------------------------------------------------------------------
    # Agent registry API
    # ------------------------------------------------------------------

    def register_agent(
        self,
        *,
        agent_id: str,
        conversation_manager: ConversationManager,
        settings: Optional[EngineSettings] = None,
        api_client: Optional[APIClient] = None,
        tool_manager: Optional[ToolManager] = None,
        action_executor: Optional[ActionExecutor] = None,
    ) -> None:
        """Register or replace an agent in the Engine registry."""
        self.agents[agent_id] = EngineAgent(
            agent_id=agent_id,
            conversation_manager=conversation_manager,
            settings=settings,
            api_client=api_client,
            tool_manager=tool_manager,
            action_executor=action_executor,
        )
        if MessageBus:
            async def receive(message: Any) -> None:
                if not await self.queue_agent_message(message):
                    raise ValueError("Target agent has no active session")

            MessageBus.get_instance().register_handler(agent_id, receive)

    def get_agent(self, agent_id: Optional[str] = None) -> Optional[EngineAgent]:
        return self.agents.get(agent_id or self.default_agent_id)

    def list_agents(self) -> List[str]:
        return list(self.agents.keys())

    def set_default_agent(self, agent_id: str) -> None:
        if agent_id not in self.agents:
            raise KeyError(f"Agent '{agent_id}' is not registered")
        self.default_agent_id = agent_id

    def unregister_agent(self, agent_id: str) -> None:
        """Remove an agent from the registry."""
        if agent_id == self.default_agent_id:
            raise ValueError("Cannot unregister the default agent")
        self.agents.pop(agent_id, None)
        self.agent_mailbox.remove(agent_id)
        if MessageBus:
            MessageBus.get_instance().unregister_handler(agent_id)
        if self.current_agent_id == agent_id:
            self.current_agent_id = self.default_agent_id

    def get_conversation_manager(self, agent_id: Optional[str] = None) -> Optional[Any]:
        resolved_agent_id = agent_id or self.current_agent_id
        # HTTP preloads happen before EngineRunState exists. Never prime a
        # request with the shared default manager: concurrent loads mutate it.
        context = get_current_execution_context()
        if not resolved_agent_id and context and context.request_id:
            resolved_agent_id = self.default_agent_id
        agent = self.get_agent(resolved_agent_id)
        if not agent:
            return None
        if resolved_agent_id:
            try:
                return self._get_scoped_conversation_manager(
                    agent.conversation_manager,
                    resolved_agent_id,
                )
            except Exception:
                logger.exception(
                    "Failed to build scoped conversation manager for agent '%s'",
                    resolved_agent_id,
                )
        return agent.conversation_manager

    # ------------------------------------------------------------------
    # MessageBus integration
    # ------------------------------------------------------------------

    @property
    def agent_mailbox(self) -> AgentMailbox:
        """Return the per-engine inbox, including for legacy constructed Engines."""
        if not hasattr(self, "_agent_mailbox"):
            self._agent_mailbox = AgentMailbox()
        return self._agent_mailbox

    async def queue_agent_message(self, message: Any) -> bool:
        """Queue steering within this Engine, without cross-runtime routing."""
        if message.recipient not in self.agents:
            return False
        manager = self.get_conversation_manager(message.recipient)
        session_id = self._conversation_session_id(manager)
        if not session_id:
            return False
        from penguin.llm.openai_socket import steer_active

        key = f"{id(self)}:{message.recipient}:{session_id}"
        if steer_active(key, message.content):
            return True
        self.agent_mailbox.enqueue(message.recipient, session_id, message)
        return True

    def setup_message_bus(
        self,
        ui_event_callback: Optional[
            Callable[[str, Dict[str, Any]], Awaitable[None]]
        ] = None,
    ) -> None:
        """Register MessageBus handlers for inter-agent communication.

        Call this after Engine initialization to enable message routing.

        Args:
            ui_event_callback: Optional callback to emit UI events (e.g., core.emit_ui_event)
        """
        if not (MessageBus and ProtocolMessage):
            logger.debug("MessageBus not available, skipping setup")
            return

        try:
            bus = MessageBus.get_instance()

            async def _human_handler(msg: ProtocolMessage) -> None:
                """Forward messages to 'human' recipient to UI."""
                if ui_event_callback:
                    payload = {
                        "agent_id": msg.sender,
                        "recipient_id": msg.recipient,
                        "content": msg.content,
                        "message_type": msg.message_type,
                        "metadata": msg.metadata,
                        "session_id": msg.session_id,
                        "message_id": msg.message_id,
                    }
                    await ui_event_callback("human_message", payload)

            bus.register_handler("human", _human_handler)
            logger.debug("MessageBus human handler registered")
        except Exception as e:
            logger.debug(f"MessageBus setup failed: {e}")

    async def route_message(
        self,
        recipient_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: Optional[Dict[str, Any]] = None,
        agent_id: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Route a message to another agent or recipient via MessageBus.

        Args:
            recipient_id: Target agent or "human"
            content: Message content
            message_type: Type of message (default: "message")
            metadata: Optional metadata dict
            agent_id: Sender agent ID (defaults to current agent)
            channel: Optional channel identifier

        Returns:
            True if message was sent, False otherwise
        """
        try:
            if not (MessageBus and ProtocolMessage):
                logger.warning("MessageBus not available for routing")
                return False

            sender = agent_id or self.current_agent_id or self.default_agent_id
            session_id = None
            try:
                cm = self.get_conversation_manager(sender)
                if cm:
                    session = cm.get_current_session()
                    session_id = getattr(session, "id", None)
            except Exception:
                pass

            msg = ProtocolMessage(
                sender=sender,
                recipient=recipient_id,
                content=content,
                message_type=message_type,
                metadata=metadata or {},
                session_id=session_id,
                channel=channel,
                message_id=str(uuid.uuid4()),
            )
            if recipient_id != "human":
                return await self.queue_agent_message(msg)
            return await MessageBus.get_instance().send(msg)
        except Exception as e:
            logger.error(f"route_message failed: {e}")
            return False

    async def send_to_agent(
        self,
        agent_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: Optional[Dict[str, Any]] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Send a message to an agent."""
        return await self.route_message(
            agent_id,
            content,
            message_type=message_type,
            metadata=metadata,
            channel=channel,
        )

    async def send_to_human(
        self,
        content: Any,
        *,
        message_type: str = "status",
        metadata: Optional[Dict[str, Any]] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Send a message to the human (UI)."""
        return await self.route_message(
            "human",
            content,
            message_type=message_type,
            metadata=metadata,
            channel=channel,
        )

    async def human_reply(
        self,
        agent_id: str,
        content: Any,
        *,
        message_type: str = "message",
        metadata: Optional[Dict[str, Any]] = None,
        channel: Optional[str] = None,
    ) -> bool:
        """Send a reply from human to an agent.

        This forces the sender identity to "human" in the envelope.
        """
        try:
            if not (MessageBus and ProtocolMessage):
                # Fallback: add as user message to the conversation
                cm = self.get_conversation_manager(agent_id)
                if cm and cm.conversation:
                    cm.conversation.add_message(
                        role="user",
                        content=content,
                        category=MessageCategory.DIALOG,
                        metadata={"via": "human_reply", **(metadata or {})},
                        message_type=message_type,
                    )
                    cm.save()
                return True

            session_id = None
            try:
                cm = self.get_conversation_manager(agent_id)
                if cm:
                    session = cm.get_current_session()
                    session_id = getattr(session, "id", None)
            except Exception:
                pass

            msg = ProtocolMessage(
                sender="human",
                recipient=agent_id,
                content=content,
                message_type=message_type,
                metadata=metadata or {},
                session_id=session_id,
                channel=channel,
            )
            return await MessageBus.get_instance().send(msg)
        except Exception as e:
            logger.error(f"human_reply failed: {e}")
            return False

    def _resolve_components(self, agent_id: Optional[str] = None):
        """Return (conversation_manager, api_client, tool_manager, action_executor)
        for the target agent, falling back to Engine shared instances.
        """
        agent = self.get_agent(agent_id)
        if agent is None:
            # Fallback to defaults for safety
            cm = self.conversation_manager
            if agent_id:
                try:
                    cm = self._get_scoped_conversation_manager(cm, agent_id)
                except Exception:
                    logger.exception(
                        "Failed to build scoped conversation manager for agent '%s'",
                        agent_id,
                    )
            return (
                cm,
                self._get_runtime_api_client(),
                self.tool_manager,
                self.action_executor,
            )
        cm = agent.conversation_manager
        if agent_id:
            try:
                cm = self._get_scoped_conversation_manager(cm, agent_id)
            except Exception:
                logger.exception(
                    "Failed to build scoped conversation manager for agent '%s'",
                    agent_id,
                )
        return (
            cm,
            agent.api_client or self._get_runtime_api_client(),
            agent.tool_manager or self.tool_manager,
            agent.action_executor or self.action_executor,
        )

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
                "engine.scope.create request=%s session=%s agent=%s cache=none base_cm=%s scoped_cm=%s scoped_session=%s",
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
            _trace_log_info(
                "engine.scope.reuse request=%s session=%s agent=%s cache=%s base_cm=%s scoped_cm=%s scoped_session=%s",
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
            run_state.scoped_conversation_managers[key] = pending
            _trace_log_info(
                "engine.scope.adopt request=%s session=%s agent=%s cache=%s base_cm=%s scoped_cm=%s scoped_session=%s",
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
            "engine.scope.create request=%s session=%s agent=%s cache=%s base_cm=%s scoped_cm=%s scoped_session=%s",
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
            "engine.scope.prime request=%s session=%s agent=%s scoped_cm=%s scoped_session=%s",
            request_id,
            execution_context.session_id if execution_context else "unknown",
            agent_id,
            hex(id(conversation_manager)),
            self._conversation_session_id(conversation_manager) or "unknown",
        )

    def _extract_usage_from_api_client(self, api_client: Any) -> Dict[str, Any]:
        """Read normalized usage metadata from the active API client handler."""
        handler = getattr(api_client, "client_handler", None)
        getter = getattr(handler, "get_last_usage", None)
        if not callable(getter):
            return {}
        try:
            usage = getter()
        except Exception:
            return {}
        return usage if isinstance(usage, dict) else {}

    def _reset_provider_attempt_usage(self) -> None:
        """Reset request-local provider usage before a logical LLM step."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get() or self._default_run_state
        run_state.provider_attempt_usage = {}

    def _record_provider_attempt_usage(self, usage: Dict[str, Any]) -> None:
        """Accumulate one provider request's normalized billed usage."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get() or self._default_run_state
        run_state.provider_attempt_usage = _accumulate_usage(
            getattr(run_state, "provider_attempt_usage", {}),
            usage,
        )

    def _consume_provider_attempt_usage(self) -> Dict[str, Any]:
        """Return and clear usage accumulated across provider retries."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get() or self._default_run_state
        usage = dict(getattr(run_state, "provider_attempt_usage", {}))
        run_state.provider_attempt_usage = {}
        return usage

    # ------------------------------------------------------------------
    # Iteration Loop Helpers
    # ------------------------------------------------------------------

    def _check_wallet_guard_termination(
        self,
        last_response: str,
        iteration_results: List[Dict[str, Any]],
        mode: str = "response",
        *,
        codeact_enabled: bool = True,
    ) -> Tuple[bool, Optional[str]]:
        """Check WALLET_GUARD conditions that should terminate the loop.

        Consolidates the common termination checks used by both run_response and run_task.

        Args:
            last_response: The assistant's response text
            iteration_results: List of action results from this iteration
            mode: "response" or "task" for logging context

        Returns:
            Tuple of (should_break, completion_status)
            - should_break: True if loop should terminate
            - completion_status: None when the model answered and the run ends
              normally (the loop then uses its default status); otherwise why
              the guard stopped a run that was not making progress
        """
        if (last_response or "").strip() == _EMPTY_RESPONSE_PLACEHOLDER:
            last_response = ""
        stripped_response = (last_response or "").strip()
        loop_state = self._get_loop_state()

        identity = tool_results_loop_identity(iteration_results)
        loop_state.advise_inspection = loop_state.inspections.observe(identity)
        tool_only_break, tool_only_reason = loop_state.check_empty_tool_only(
            last_response,
            iteration_results,
            identity=identity,
        )
        if tool_only_break:
            logger.warning(
                "[WALLET_GUARD] Breaking %s: %s after %s consecutive empty tool-only iterations (repeated_signature=%s)",
                mode,
                tool_only_reason,
                loop_state.empty_tool_only_count,
                loop_state.repeated_tool_only_count,
            )
            return True, tool_only_reason

        # Check for no-action completion (models that don't use CodeAct format)
        if not iteration_results and last_response:
            if not codeact_enabled:
                return True, None
            has_action_tags = bool(
                re.search(r"<\w+>.*?</\w+>", last_response, re.DOTALL)
            )
            if not has_action_tags:
                logger.debug(
                    f"[WALLET_GUARD] No actions in {mode} response, treating as complete (model may not support CodeAct)"
                )
                return True, None

        # Tool-only turns are valid for providers like OpenAI/Codex. Treat an
        # empty assistant transcript as in-progress work rather than a loop.
        if iteration_results and (
            not stripped_response or allow_repeated_verification(identity)
        ):
            loop_state.empty_response_count = 0
            loop_state.repeat_count = 0
            loop_state.last_response_hash = None
            return False, None

        # Check for confused model echoing tool results
        if last_response and "[Tool Result]" in last_response:
            logger.warning(
                f"[WALLET_GUARD] Breaking {mode}: model is echoing tool results as text"
            )
            return True, "tool_result_echo"

        # Check for repeated/looping responses
        if loop_state.check_repeated(last_response, identity.fingerprint):
            logger.warning(
                f"[WALLET_GUARD] Breaking {mode}: response repeated {loop_state.repeat_count} times"
            )
            return True, "repeated_response"

        # Check for empty/trivial responses
        # Tool-bearing turns with assistant text still reset the trivial counter.
        if iteration_results:
            loop_state.empty_response_count = 0
            return False, None

        is_empty_or_trivial, should_break = loop_state.check_trivial(last_response)

        # DIAGNOSTIC: Log trivial responses
        if is_empty_or_trivial or len(last_response or "") < 20:
            last_action = (
                iteration_results[-1].get("action") if iteration_results else "none"
            )
            logger.warning(
                f"[WALLET_GUARD] Trivial response in {mode}: "
                f"raw={repr(last_response)}, "
                f"stripped_len={len(stripped_response)}, "
                f"last_action={last_action}, "
                f"iter={self.current_iteration}"
            )

        if is_empty_or_trivial:
            logger.debug(
                f"Empty/trivial response #{loop_state.empty_response_count} ({mode}): '{stripped_response[:20] if stripped_response else '(empty)'}'"
            )

        if should_break:
            logger.warning(
                f"[WALLET_GUARD] Breaking {mode}: {loop_state.empty_response_count} consecutive trivial responses"
            )
            return True, "empty_responses"

        return False, None

    def _suppress_empty_tool_only_placeholder(
        self,
        cm: ConversationManager,
        assistant_response: str,
        iteration_results: List[Dict[str, Any]],
    ) -> str:
        """Remove display-only empty placeholders before completion detection."""
        if assistant_response != _EMPTY_RESPONSE_PLACEHOLDER:
            return assistant_response

        try:
            conversation = getattr(cm, "conversation", None)
            session = getattr(conversation, "session", None)
            messages = getattr(session, "messages", None)
            last_message = (
                messages[-1] if isinstance(messages, list) and messages else None
            )
            if (
                last_message is not None
                and getattr(last_message, "role", None) == "assistant"
                and getattr(last_message, "content", None) == assistant_response
            ):
                messages.pop()
                if hasattr(conversation, "_modified"):
                    conversation._modified = True
                if getattr(conversation, "session_manager", None) and getattr(
                    session, "id", None
                ):
                    try:
                        conversation.session_manager.mark_session_modified(session.id)
                    except Exception:
                        logger.debug(
                            "Failed to mark session modified after suppressing empty tool-only placeholder",
                            exc_info=True,
                        )
                logger.info(
                    "Suppressed generic empty-response placeholder for valid tool-only turn"
                )
        except Exception:
            logger.debug(
                "Failed to suppress empty tool-only placeholder",
                exc_info=True,
            )
        return ""

    def _build_tool_only_stall_note(self, status: Optional[str]) -> str:
        """Return a user-facing explanation for stalled tool-only loops."""
        if not isinstance(status, str):
            return ""
        note = _TOOL_ONLY_STALL_NOTES.get(status, "")
        if not note:
            return ""
        if status in DELIVERY_STALL_NOTES:
            return note

        loop_state = self._get_loop_state()
        repeated_tool = loop_state.last_tool_only_summary.strip()
        if repeated_tool:
            note = f"{note} Repeated tool result: {repeated_tool}."
        return f"{note} Automatic recovery did not produce forward progress."

    async def _record_tool_only_stall_note(
        self,
        cm: ConversationManager,
        status: Optional[str],
    ) -> str:
        """Persist a clearer terminal note for stalled tool-only loops."""
        note = self._build_tool_only_stall_note(status)
        if not note:
            return ""

        try:
            session_messages = (
                cm.conversation.session.messages
                if hasattr(cm.conversation, "session")
                else []
            )
            last_msg = session_messages[-1] if session_messages else None
            already_added = (
                last_msg
                and getattr(last_msg, "role", None) == "assistant"
                and getattr(last_msg, "content", None) == note
            )
        except Exception:
            already_added = False

        if not already_added:
            cm.conversation.add_assistant_message(note)
            await self._save_conversation(cm, async_save=True)
        return note

    def _queue_stall_recovery(self, cm: Any, status: Optional[str]) -> bool:
        """Offer one corrective turn; never replay the stalled tool automatically."""
        state = self._get_loop_state()
        if status in DELIVERY_STALL_NOTES and status != "tool_delivery_completed":
            return False
        if status not in _TOOL_ONLY_STALL_NOTES or state.stall_recovery_attempted:
            return False
        cm.conversation.add_message(
            role="system",
            content=(
                "The same tool result has repeated without progress. Continue the "
                "authorized task using the retained results; choose a different next "
                "step or explain a concrete blocker. Do not ask the user to resume. "
                "Tool execution status is not process lifecycle status. For an exited "
                "process consume its exit code and retained output; for a running "
                "process use its existing process_id. Do not restart commands or "
                "replay mutations without checking whether they already ran. "
                f"Repeated result: {state.last_tool_only_summary}"
            ),
            category=MessageCategory.SYSTEM_OUTPUT,
            metadata={"type": "tool_loop_recovery", "reason": status},
        )
        state.stall_recovery_attempted = True
        return True

    def _looks_like_malformed_action_output(self, response: str) -> bool:
        """Return whether text looks like a partial or malformed tool call."""
        if not isinstance(response, str) or not response.strip():
            return False
        if parse_action(response):
            return False

        stripped = response.strip()
        if re.search(rf"</(?:{_ACTION_TAG_NAME_PATTERN})>", stripped, re.IGNORECASE):
            return True
        if re.search(
            rf"<(?:{_ACTION_TAG_NAME_PATTERN})>(?:(?!</).)*$",
            stripped,
            re.DOTALL | re.IGNORECASE,
        ):
            return True
        if re.search(
            rf"<(?:{_ACTION_TAG_NAME_PATTERN})?[^>]*$", stripped, re.IGNORECASE
        ):
            return True
        return False

    def _queue_malformed_action_repair_note(
        self,
        cm: Any,
        response: str,
        *,
        mode: str,
    ) -> None:
        """Ask the model to repair the broken tool syntax in ``response``."""
        request_id, session_id = self._trace_request_fields()
        preview = self._trace_preview(response)
        logger.warning(
            "[WALLET_GUARD] Malformed action syntax in %s response request=%s session=%s preview=%r",
            mode,
            request_id,
            session_id or "unknown",
            preview,
        )
        try:
            cm.conversation.add_message(
                role="system",
                content=(
                    "The previous assistant response ended with malformed or partial tool syntax. "
                    "Do not treat it as complete. Repair by continuing with either plain assistant text "
                    "or one complete valid tool tag. Do not emit dangling XML-like fragments."
                ),
                category=MessageCategory.SYSTEM_OUTPUT,
                metadata={
                    "type": "malformed_action_output",
                    "mode": mode,
                    "preview": preview,
                },
                message_type="status",
            )
        except Exception:
            logger.exception("Failed to record malformed action repair note")
            return

        _trace_log_info(
            "engine.action.repair request=%s session=%s mode=%s conv_session=%s preview=%r",
            request_id,
            session_id or "unknown",
            mode,
            self._conversation_session_id(cm) or "unknown",
            preview,
        )

    async def _iteration_loop(
        self,
        cm: ConversationManager,
        config: LoopConfig,
        max_iterations: int | None,
    ) -> Dict[str, Any]:
        """Unified iteration loop for both run_response and run_task modes.

        This method consolidates the shared loop logic, using LoopConfig to handle
        the differences between modes.

        Args:
            cm: Conversation manager for the target agent
            config: Loop configuration specifying mode-specific behavior
            max_iterations: Optional explicit iteration limit. ``None`` runs until
                another completion, interruption, or failure condition occurs.

        Returns:
            Dict with 'assistant_response', 'iterations', 'action_results', 'status', 'execution_time'
        """
        last_response = ""
        all_action_results = []
        cumulative_usage: Dict[str, Any] = {}
        completion_status = config.default_completion_status
        limit_status = (
            "max_iterations" if config.mode == "response" else "iterations_exceeded"
        )
        finish_status: str | None = None
        finish_summary: str | None = None
        provider_error: dict[str, Any] | None = None

        def budget_spent() -> bool:
            return (
                config.token_budget is not None
                and int(cumulative_usage.get("total_tokens", 0) or 0)
                >= config.token_budget
            )

        # Reset loop state for this run
        self._get_loop_state().reset()

        # Publish task start event if enabled
        if config.enable_events and config.task_metadata:
            await self._publish_task_event(
                "STARTED",
                config.task_metadata,
                {
                    "task_prompt": config.task_metadata.get("prompt", ""),
                    "max_iterations": max_iterations,
                    "context": config.task_metadata.get("context"),
                },
            )

        try:
            while max_iterations is None or self.current_iteration < max_iterations:
                if budget_spent():
                    completion_status = "budget_limited"
                    break

                self.current_iteration += 1
                iteration_started = time.perf_counter()
                logger.debug(
                    f"Engine iteration {self.current_iteration} ({config.mode})"
                )
                request_id, session_id = self._trace_request_fields()
                _trace_log_info(
                    "engine.loop.iteration.start request=%s session=%s mode=%s "
                    "iteration=%s max_iterations=%s",
                    request_id,
                    session_id or "unknown",
                    config.mode,
                    self.current_iteration,
                    max_iterations,
                )

                # Check for external stop conditions
                if await self._check_stop():
                    completion_status = "stopped"
                    break

                # Execute LLM step
                response_data = await self._llm_step(
                    tools_enabled=True,
                    streaming=config.streaming,
                    stream_callback=config.stream_callback,
                    agent_id=self.current_agent_id,
                )

                last_response = response_data.get("assistant_response", "")
                iteration_results = response_data.get("action_results", [])
                usage_data = response_data.get("usage")
                cumulative_usage = _accumulate_usage(cumulative_usage, usage_data)
                last_response = self._suppress_empty_tool_only_placeholder(
                    cm,
                    last_response,
                    iteration_results,
                )

                logger.debug(
                    f"[LOOP DEBUG] {config.mode} iter {self.current_iteration}: "
                    f"response_len={len(last_response or '')}, actions={len(iteration_results)}"
                )

                # _llm_step has already closed this turn. Let the scheduled
                # terminal event reach the UI before the next step starts.
                if config.manage_streaming_state and hasattr(cm, "core") and cm.core:
                    await asyncio.sleep(UI_ASYNC_SLEEP_SECONDS)

                # Save conversation state
                await self._save_conversation(cm, async_save=config.async_save)

                # Collect action results
                if iteration_results:
                    all_action_results.extend(iteration_results)

                    # Display results via message callback (run_task mode)
                    if config.message_callback:
                        for result_info in iteration_results:
                            if isinstance(result_info, dict):
                                action_name = result_info.get("action", "UnknownAction")
                                result_str = result_info.get("result", "")
                                status = result_info.get("status", "completed")
                                callback_type = (
                                    "tool_result"
                                    if status == "completed"
                                    else "tool_error"
                                )
                                await config.message_callback(
                                    result_str, callback_type, action_name=action_name
                                )
                            else:
                                await config.message_callback(
                                    str(result_info), "system_output"
                                )

                # Publish progress event if enabled
                if config.enable_events and config.task_metadata:
                    await self._publish_task_event(
                        "PROGRESSED",
                        config.task_metadata,
                        {
                            "iteration": self.current_iteration,
                            "max_iterations": max_iterations,
                            "response": last_response,
                            "progress": (
                                min(
                                    100,
                                    int(100 * self.current_iteration / max_iterations),
                                )
                                if max_iterations is not None
                                else None
                            ),
                        },
                    )

                _trace_log_info(
                    "engine.loop.iteration.done request=%s session=%s mode=%s "
                    "iteration=%s duration_ms=%.2f response_len=%s actions=%s "
                    "usage=%s",
                    request_id,
                    session_id or "unknown",
                    config.mode,
                    self.current_iteration,
                    (time.perf_counter() - iteration_started) * 1000,
                    len(last_response or ""),
                    len(iteration_results),
                    usage_data if isinstance(usage_data, dict) else {},
                )

                # An uncertain mutation must never advance to a finish signal
                # or be silently reissued when a steering message is queued.
                if reason := delivery_problem(iteration_results):
                    self._get_loop_state().last_tool_only_summary = ""
                    if self._queue_stall_recovery(cm, reason):
                        await self._save_conversation(cm, async_save=True)
                        continue
                    completion_status = reason
                    last_response = await self._record_tool_only_stall_note(cm, reason)
                    break

                # Steering received during this step gets a model turn before
                # accepting completion, when the budgets allow another turn.
                # Otherwise a finish signal stands and the message stays
                # queued for the agent's next run.
                if (
                    (max_iterations is None or self.current_iteration < max_iterations)
                    and not budget_spent()
                    and self.agent_mailbox.has_pending(
                        self.current_agent_id or self.default_agent_id,
                        self._conversation_session(cm),
                    )
                ):
                    continue

                # Check for explicit termination signal
                (
                    termination_detected,
                    finish_status,
                    finish_summary,
                ) = self._check_termination_signal(
                    iteration_results,
                    config.termination_action,
                )
                if termination_detected:
                    if config.mode == "task":
                        completion_status = "pending_review"
                        logger.info(
                            f"Task completion signal detected via '{config.termination_action}' (status: {finish_status})"
                        )

                        if config.enable_events and config.task_metadata:
                            await self._publish_task_event(
                                "COMPLETED",
                                config.task_metadata,
                                {
                                    "response": last_response,
                                    "iteration": self.current_iteration,
                                    "max_iterations": max_iterations,
                                    "finish_status": finish_status,
                                    "finish_summary": finish_summary,
                                    "requires_review": True,
                                },
                            )
                    else:
                        logger.debug(
                            f"Response completion: {config.termination_action} tool called"
                        )
                    break

                if budget_spent():
                    completion_status = "budget_limited"
                    break

                # Recovery turns (output-limit continuation, malformed-syntax
                # repair) each have a cap. Their counters reset only after an
                # ordinary turn, so alternating between them still ends.
                loop_state = self._get_loop_state()
                if response_data.get("finish_reason") == FinishReason.LENGTH:
                    loop_state.output_continuation_count += 1
                    if (
                        loop_state.output_continuation_count
                        > MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS
                    ):
                        logger.warning(
                            "Output limit reached %s times without an ordinary "
                            "turn; stopping.",
                            loop_state.output_continuation_count,
                        )
                        completion_status = limit_status
                        break
                    if (
                        max_iterations is None
                        or self.current_iteration < max_iterations
                    ):
                        cm.conversation.add_message(
                            "system", _OUTPUT_BOUNDARY_CONTINUATION
                        )
                        await self._save_conversation(cm, async_save=config.async_save)
                    continue

                # Debug: Check if termination signal mentioned but not parsed correctly
                if (
                    last_response
                    and config.termination_action in last_response.lower()
                    and not termination_detected
                ):
                    logger.warning(
                        f"[LOOP DEBUG] Response contains '{config.termination_action}' text but wasn't parsed as action. "
                        f"Preview: {last_response[:100]}..."
                    )

                if (
                    last_response
                    and config.completion_phrases
                    and any(
                        phrase in last_response for phrase in config.completion_phrases
                    )
                    and not termination_detected
                ):
                    logger.info(
                        "Completion phrase detected in %s loop output without explicit action.",
                        config.mode,
                    )
                    completion_status = (
                        "completion_phrase"
                        if config.mode == "task"
                        else config.default_completion_status
                    )
                    break

                codeact_enabled = response_data.get("codeact_enabled", True)
                if (
                    not iteration_results
                    and codeact_enabled
                    and self._looks_like_malformed_action_output(last_response)
                ):
                    loop_state.malformed_repair_count += 1
                    if loop_state.malformed_repair_count > MAX_MALFORMED_ACTION_REPAIRS:
                        logger.warning(
                            "Malformed tool syntax %s times without an ordinary "
                            "turn; stopping.",
                            loop_state.malformed_repair_count,
                        )
                        completion_status = limit_status
                        break
                    self._queue_malformed_action_repair_note(
                        cm, last_response, mode=config.mode
                    )
                    await self._save_conversation(cm, async_save=config.async_save)
                    if config.message_callback:
                        await config.message_callback(
                            "Assistant returned malformed tool syntax; requesting a repair turn.",
                            "system_output",
                        )
                    continue

                loop_state.output_continuation_count = 0
                loop_state.malformed_repair_count = 0

                # WALLET_GUARD: Consolidated termination checks
                should_break, guard_status = self._check_wallet_guard_termination(
                    last_response,
                    iteration_results,
                    mode=config.mode,
                    codeact_enabled=codeact_enabled,
                )
                if should_break:
                    if self._queue_stall_recovery(cm, guard_status):
                        await self._save_conversation(cm, async_save=True)
                        continue
                    if guard_status in _TOOL_ONLY_STALL_NOTES:
                        last_response = await self._record_tool_only_stall_note(
                            cm,
                            guard_status,
                        )
                    completion_status = guard_status or config.default_completion_status
                    break
                if loop_state.advise_inspection:
                    cm.conversation.add_message(
                        role="system",
                        content=(
                            "Recent inspections returned unchanged results. Use the "
                            "retained evidence to take the next authorized step or "
                            "identify the missing prerequisite. Recheck if the "
                            "workspace changed or you need a specific new fact."
                        ),
                        category=MessageCategory.SYSTEM_OUTPUT,
                        metadata={"type": "unchanged_inspections"},
                    )
                    await self._save_conversation(cm, async_save=config.async_save)

            else:
                # The loop condition expired without an explicit or guarded break.
                if budget_spent():
                    completion_status = "budget_limited"
                else:
                    completion_status = limit_status

        except asyncio.CancelledError:
            # Keep what the run already did; the caller decides what a cancel
            # means. The provider step has already discarded its stream.
            try:
                cm.save()
            except Exception:
                logger.warning(
                    "Failed to save conversation after cancellation", exc_info=True
                )
            raise

        except (LLMEmptyResponseError, LLMProviderError) as exc:
            cumulative_usage = _accumulate_usage(
                cumulative_usage,
                self._consume_provider_attempt_usage(),
            )
            failure = await self._provider_failure(cm, exc)
            completion_status = failure["status"]
            provider_error = failure["error"]
            last_response = ""
            if config.message_callback:
                await config.message_callback(provider_error["message"], "error")

            if config.enable_events and config.task_metadata:
                await self._publish_task_event(
                    "FAILED",
                    config.task_metadata,
                    {
                        "error": provider_error["message"],
                        "recoverable": failure["recoverable"],
                        "diagnostic_id": provider_error["diagnostic_id"],
                        "iteration": self.current_iteration,
                        "max_iterations": max_iterations,
                    },
                )

        except Exception as e:
            cumulative_usage = _accumulate_usage(
                cumulative_usage,
                self._consume_provider_attempt_usage(),
            )
            logger.error(f"Error in {config.mode} loop: {str(e)}")
            completion_status = "error"
            if config.mode == "response":
                last_response = f"Error occurred: {e}"
            if config.message_callback:
                await config.message_callback(f"Error: {str(e)}", "error")

            if config.enable_events and config.task_metadata:
                await self._publish_task_event(
                    "FAILED",
                    config.task_metadata,
                    {
                        "error": str(e),
                        "iteration": self.current_iteration,
                        "max_iterations": max_iterations,
                    },
                )

        return {
            "assistant_response": last_response,
            "iterations": self.current_iteration,
            "action_results": all_action_results,
            "usage": cumulative_usage,
            "status": completion_status,
            "finish_status": finish_status,
            "finish_summary": finish_summary,
            "error": provider_error,
            "recoverable": (
                bool(provider_error.get("retryable"))
                if provider_error is not None
                else None
            ),
            "execution_time": (datetime.utcnow() - self.start_time).total_seconds(),
        }

    def _check_termination_signal(
        self,
        iteration_results: List[Dict[str, Any]],
        termination_action: str,
    ) -> Tuple[bool, str | None, str | None]:
        """Check if termination signal was received in iteration results.

        Args:
            iteration_results: Action results from current iteration
            termination_action: Action name that signals termination

        Returns:
            Tuple of (signal_detected, finish_status, finish_summary).
        """
        for result in iteration_results:
            if not isinstance(result, dict):
                continue

            action_name = result.get("action", "")
            is_termination_action = action_name == termination_action or (
                termination_action == "finish_task" and action_name == "task_completed"
            )
            if not is_termination_action or result.get("status") != "completed":
                continue

            if termination_action != "finish_task":
                return True, None, None

            arguments = result.get("tool_arguments")
            payload: dict[str, Any] | None = None
            legacy_summary: str | None = None
            if isinstance(arguments, dict):
                payload = arguments
            elif isinstance(arguments, str) and arguments.strip():
                try:
                    parsed = json.loads(arguments)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    payload = parsed
                elif (
                    action_name == "task_completed"
                    and not arguments.lstrip().startswith(("{", "["))
                ):
                    legacy_summary = arguments.strip()

            summary = legacy_summary
            if payload is not None:
                raw_summary = payload.get("summary")
                if isinstance(raw_summary, str) and raw_summary.strip():
                    summary = raw_summary.strip()

                raw_status = payload.get("status")
                if isinstance(raw_status, str):
                    normalized_status = raw_status.strip().lower()
                    if normalized_status in _VALID_TASK_FINISH_STATUSES:
                        return True, normalized_status, summary

            result_output = result.get("result", "")
            if action_name == "task_completed" and isinstance(result_output, str):
                legacy_match = _LEGACY_TASK_FINISH_STATUS_PATTERN.search(result_output)
                if legacy_match:
                    return True, legacy_match.group(1), summary

        return False, None, None

    async def _publish_task_event(
        self,
        event_type: str,
        task_metadata: Dict[str, Any],
        extra_data: Dict[str, Any],
    ) -> None:
        """Publish a task event to EventBus.

        Args:
            event_type: Event type (STARTED, PROGRESSED, COMPLETED, FAILED)
            task_metadata: Task metadata dict with id, name, context
            extra_data: Additional event-specific data
        """
        try:
            from penguin.utils.events import EventBus, TaskEvent

            event_bus = EventBus.get_instance()
            event_value = getattr(TaskEvent, event_type, None)
            if event_value:
                if event_type in {"COMPLETED", "FAILED"}:
                    extra_data = aggregate_result(extra_data)
                await event_bus.publish(
                    event_value.value,
                    {
                        "task_id": task_metadata.get("id"),
                        "task_name": task_metadata.get("name"),
                        "context": task_metadata.get("context"),
                        "message_type": "status",
                        **extra_data,
                    },
                )
        except (ImportError, AttributeError):
            logger.debug(f"EventBus not available for {event_type} event")

    async def _save_conversation(
        self, cm: ConversationManager, async_save: bool = False
    ) -> None:
        """Save conversation state, optionally using async executor.

        Args:
            cm: ConversationManager to save
            async_save: If True, use run_in_executor for non-blocking save
        """
        def _save_and_flush() -> None:
            cm.save()
            sm = getattr(getattr(cm, "conversation", None), "session_manager", None)
            flusher = getattr(sm, "flush_pending_saves", None)
            if callable(flusher):
                flusher()

        if async_save:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, _save_and_flush)
            except Exception as save_err:
                logger.warning(f"Failed to save conversation state: {save_err}")
        else:
            _save_and_flush()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run_single_turn(
        self,
        prompt: str,
        *,
        image_paths: Optional[List[str]] = None,
        tools_enabled: bool = True,
        streaming: Optional[bool] = None,
        stream_callback: Optional[Callable[[str], None]] = None,
        agent_id: Optional[str] = None,
        agent_role: Optional[str] = None,
        api_client_override: Optional[Any] = None,
        model_config_override: Optional[Any] = None,
    ):
        """Run a single reasoning cycle for the requested agent/role."""
        selected, lite_output = await self._resolve_agent(
            agent_id=agent_id, agent_role=agent_role, prompt=prompt
        )
        if lite_output is not None:
            return lite_output
        if selected is None:
            return {
                "assistant_response": "",
                "action_results": [],
                "status": "no_agent",
            }

        with self._run_state_scope(
            selected, api_client_override, model_config_override
        ):
            cm, _api, _tm, _ae = self._resolve_components(self.current_agent_id)
            cm.conversation.prepare_conversation(prompt, image_paths=image_paths)
            async with child_turn(getattr(_tm, "_core", None)):
                try:
                    result = await self._llm_step(
                        tools_enabled=tools_enabled,
                        streaming=streaming,
                        stream_callback=stream_callback,
                        agent_id=self.current_agent_id,
                    )
                except (LLMEmptyResponseError, LLMProviderError) as exc:
                    result = {
                        **await self._provider_failure(cm, exc),
                        "action_results": [],
                        "usage": self._consume_provider_attempt_usage(),
                    }
                return aggregate_result(result)

    async def stream(self, prompt: str, *, agent_id: Optional[str] = None):
        """Yield chunks as they arrive (if provider supports streaming)."""
        async for chunk in self._llm_stream(prompt, agent_id=agent_id):
            yield chunk

    async def run_response(
        self,
        prompt: str,
        *,
        image_paths: Optional[List[str]] = None,
        max_iterations: Optional[int] = None,
        streaming: Optional[bool] = None,
        stream_callback: Optional[Callable[[str], None]] = None,
        agent_id: Optional[str] = None,
        agent_role: Optional[str] = None,
        api_client_override: Optional[Any] = None,
        model_config_override: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Multi-step conversational loop for natural conversation flow.

        Runs ``_iteration_loop`` in response mode, so it ends by the same rules
        as ``run_task``: the model answers without tool calls (``completed``),
        a completed legacy ``finish_response`` call, a stop request
        (``stopped``), the iteration or recovery-turn limit (``max_iterations``),
        or an error. A failure is also reported as the assistant response.

        Each iteration creates separate messages in the conversation.

        Args:
            prompt: The initial prompt to process
            image_paths: Optional list of image paths for multi-modal inputs
            max_iterations: Optional explicit iteration limit. ``None`` runs
                until a natural or external terminal condition.
            streaming: Whether to use streaming for responses
            stream_callback: Optional callback for streaming chunks

        Returns:
            Dictionary with final response and execution metadata
        """
        max_iters = max_iterations
        # Prepare conversation with initial prompt for the selected agent
        selected, lite_output = await self._resolve_agent(
            agent_id=agent_id, agent_role=agent_role, prompt=prompt
        )
        if lite_output is not None:
            lite_output.setdefault("iterations", 0)
            lite_output.setdefault("execution_time", 0.0)
            return lite_output
        if selected is None:
            return {
                "assistant_response": "",
                "iterations": 0,
                "action_results": [],
                "status": "no_agent",
                "execution_time": 0.0,
            }

        with self._run_state_scope(
            selected, api_client_override, model_config_override
        ):
            self.current_iteration = 0
            self.start_time = datetime.utcnow()
            cm, _api, _tm, _ae = self._resolve_components(self.current_agent_id)
            cm.conversation.prepare_conversation(prompt, image_paths=image_paths)
            config = LoopConfig(
                mode="response",
                termination_action="finish_response",
                streaming=(
                    streaming
                    if streaming is not None
                    else self.settings.streaming_default
                ),
                stream_callback=stream_callback,
                manage_streaming_state=True,
                async_save=True,
                default_completion_status="completed",
            )
            async with child_turn(getattr(_tm, "_core", None)):
                return aggregate_result(await self._iteration_loop(cm, config, max_iters))

    async def run_task(
        self,
        task_prompt: str,
        image_paths: Optional[List[str]] = None,
        max_iterations: Optional[int] = None,
        task_context: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
        task_name: Optional[str] = None,
        completion_phrases: Optional[List[str]] = None,
        on_completion: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        enable_events: bool = True,
        message_callback: Optional[Callable[[str, str], Awaitable[None]]] = None,
        agent_id: Optional[str] = None,
        agent_role: Optional[str] = None,
        api_client_override: Optional[Any] = None,
        model_config_override: Optional[Any] = None,
        token_budget: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run a task-oriented reasoning loop using the shared iteration engine.

        This method performs task-mode setup, prepares task_metadata, builds a
        task-mode LoopConfig, and delegates the actual loop mechanics to
        `_iteration_loop(...)`.

        Args:
            task_prompt: The prompt describing the task to execute.
            image_paths: Optional image inputs for multimodal task execution.
            max_iterations: Optional explicit iteration limit for the task loop.
                ``None`` means no Penguin-local iteration limit.
            task_context: Optional task-scoped metadata/context.
            task_id: Optional explicit task identifier. If omitted, a generated
                fallback identifier is used.
            task_name: Optional human-readable task name.
            completion_phrases: Optional additional completion phrases checked by
                `_iteration_loop(...)` through ``LoopConfig.completion_phrases``.
            on_completion: Optional async callback invoked with the final result.
            enable_events: Whether task progress/completion events should be
                published.
            message_callback: Optional async callback for streamed assistant/tool
                output. The public callback contract is ``(chunk, message_type)``.
            agent_id: Optional explicit agent id override.
            agent_role: Optional agent role for agent resolution.
            api_client_override: Optional API client override for the resolved run.
            model_config_override: Optional model config override for the resolved
                run.
            token_budget: Optional non-negative billed-token ceiling for this run.

        Returns:
            A dictionary containing the final assistant response, iteration count,
            action results, status, execution time, and attached ``task`` metadata.
            Task-mode success typically resolves to ``pending_review`` after an
            explicit task finish signal or equivalent completion phrase.

        Raises:
            Exception: Propagates agent resolution, component preparation,
                `_iteration_loop(...)`, and ``on_completion`` callback failures.

        Examples:
            ```python
            result = await engine.run_task(
                task_prompt="Implement the feature",
                task_name="Feature Work",
            )

            async def callback(chunk: str, message_type: str):
                print(message_type, chunk)

            result = await engine.run_task(
                task_prompt="Investigate the bug",
                message_callback=callback,
            )
            ```
        """
        if token_budget is not None and (
            isinstance(token_budget, bool)
            or not isinstance(token_budget, int)
            or token_budget < 0
        ):
            raise ValueError("token_budget must be a non-negative integer or None")

        max_iters = max_iterations
        task_start_time = datetime.utcnow()
        task_metadata = {
            "id": task_id
            or (
                f"task_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_"
                f"{uuid.uuid4().hex}"
            ),
            "name": task_name or "Unnamed Task",
            "context": task_context or {},
            "max_iterations": max_iters,
            "start_time": task_start_time.isoformat(),
            "prompt": task_prompt,
        }
        if token_budget == 0:
            result = {
                "assistant_response": "",
                "iterations": 0,
                "action_results": [],
                "usage": {},
                "status": "budget_limited",
                "finish_status": None,
                "finish_summary": None,
                "execution_time": (datetime.utcnow() - task_start_time).total_seconds(),
                "task": task_metadata,
            }
            if on_completion:
                try:
                    await on_completion(result)
                except Exception:
                    logger.exception("Error in completion callback")
                    raise
            return result

        selected, lite_output = await self._resolve_agent(
            agent_id=agent_id,
            agent_role=agent_role,
            prompt=task_prompt,
            context=task_context,
        )
        if lite_output is not None:
            lite_output.setdefault("completion_type", "lite_agent")
            return lite_output
        if selected is None:
            selected = self.default_agent_id

        with self._run_state_scope(
            selected, api_client_override, model_config_override
        ):
            self.current_iteration = 0
            self.start_time = task_start_time
            cm, _api, _tm, _ae = self._resolve_components(self.current_agent_id)
            internal_prompt = bool(
                task_context and task_context.get("internal_prompt") is True
            )
            prepare_kwargs: Dict[str, Any] = {"image_paths": image_paths}
            if internal_prompt:
                prepare_kwargs.update(
                    {
                        "category": MessageCategory.INTERNAL,
                        "metadata": {
                            "internal_prompt": True,
                            "visibility": "internal",
                        },
                    }
                )
            cm.conversation.prepare_conversation(task_prompt, **prepare_kwargs)

            telemetry = getattr(self, "telemetry", None)
            if telemetry is not None:
                await telemetry.record_task(self.current_agent_id, task_name)

            all_completion_phrases = [TASK_COMPLETION_PHRASE]
            if completion_phrases:
                all_completion_phrases.extend(completion_phrases)
            task_streaming = self.settings.streaming_default
            override_streaming = getattr(
                model_config_override,
                "streaming_enabled",
                None,
            )
            if isinstance(override_streaming, bool):
                task_streaming = override_streaming

            async def task_message_callback_wrapper(
                chunk: str,
                message_type: str,
                action_name: Optional[str] = None,
            ) -> None:
                if message_callback:
                    await message_callback(chunk, message_type)

            async def task_stream_adapter(
                chunk: str,
                message_type: str = "assistant",
                action_name: Optional[str] = None,
            ) -> None:
                await task_message_callback_wrapper(
                    chunk,
                    message_type,
                    action_name=action_name,
                )

            config = LoopConfig(
                mode="task",
                termination_action="finish_task",
                completion_phrases=all_completion_phrases,
                streaming=task_streaming,
                stream_callback=task_stream_adapter if message_callback else None,
                manage_streaming_state=False,
                async_save=True,
                enable_events=enable_events,
                task_metadata=task_metadata,
                message_callback=(
                    task_message_callback_wrapper if message_callback else None
                ),
                default_completion_status="implicit_completion",
                token_budget=token_budget,
            )

            async with child_turn(getattr(_tm, "_core", None)):
                result = aggregate_result(await self._iteration_loop(cm, config, max_iters))
            result["task"] = task_metadata

            if on_completion:
                try:
                    await on_completion(result)
                except Exception:
                    logger.exception("Error in completion callback")
                    raise

            return result

    async def _execute_lite_agent(
        self,
        role: Optional[str],
        prompt: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not role:
            return None
        coordinator = getattr(self, "coordinator", None)
        if not coordinator:
            return None
        result = await coordinator.execute_lite_agents(role, prompt, metadata=metadata)
        if result:
            result.setdefault("iterations", 0)
            result.setdefault("execution_time", 0.0)
            result.setdefault("action_results", [])
        return result

    async def _resolve_agent(
        self,
        *,
        agent_id: Optional[str],
        agent_role: Optional[str],
        prompt: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        if agent_id:
            if self.get_agent(agent_id) is not None:
                return agent_id, None
            logger.warning(
                "Unknown requested agent '%s'; using default agent '%s'",
                agent_id,
                self.default_agent_id,
            )
            return self.default_agent_id, None
        coordinator = getattr(self, "coordinator", None)
        if not coordinator or not agent_role:
            return self.default_agent_id, None
        selected = coordinator.select_agent(agent_role)
        if selected:
            return selected, None
        lite = await self._execute_lite_agent(agent_role, prompt, metadata=context)
        if lite is not None:
            return None, lite
        return self.default_agent_id, None

    # ------------------------------------------------------------------
    # Child‑engine spawning (stub – process mode)
    # ------------------------------------------------------------------

    async def spawn_child(
        self,
        *,
        purpose: str = "child",
        inherit_tools: bool = False,
        shared_conversation: bool = False,
    ) -> "Engine":
        """Spawn a sub‑engine in a separate process.  Minimal stub for now."""
        logger.warning("spawn_child is a stub – running in‑process for now")
        base_cm = self.get_conversation_manager() or self.conversation_manager
        cm = (
            base_cm
            if shared_conversation
            else ConversationManager(
                model_config=base_cm.model_config,
                api_client=self.api_client,
                workspace_path=base_cm.workspace_path,
                system_prompt=base_cm.conversation.system_prompt,
            )
        )
        tm = (
            self.tool_manager
            if inherit_tools
            else ToolManager(
                config=self.tool_manager.config
                if hasattr(self.tool_manager, "config")
                else {},
                log_error_func=self.tool_manager.error_handler,
            )
        )
        ae = ActionExecutor(tm, self.action_executor.task_manager, cm.conversation)
        return Engine(
            self.settings,
            cm,
            self.api_client,
            tm,
            ae,
            stop_conditions=self.stop_conditions,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _prepare_responses_tools(
        self, tool_manager: Any, model_config: Any = None
    ) -> dict[str, Any]:
        """Prepare Responses API tools payload if enabled.

        Returns:
            Dict with 'tools' and 'tool_choice' keys if applicable, empty dict otherwise.
        """
        try:
            return prepare_responses_tool_kwargs(
                model_config
                if model_config is not None
                else self._get_runtime_model_config(),
                tool_manager,
            )
        except Exception as exc:
            logger.debug("Failed to prepare Responses tools: %s", exc)
            return {}

    def _build_empty_response_diagnostics(
        self,
        api_client: APIClient,
        messages: List[Dict[str, Any]],
        raw_response: Optional[str],
    ) -> Dict[str, Any]:
        """Build detailed diagnostics for empty response errors.

        Args:
            api_client: The API client used
            messages: The messages sent to the API
            raw_response: The raw response (may be empty string, whitespace, or None)

        Returns:
            Dict with 'summary', 'user_message', and detailed diagnostic fields
        """
        provider_error = None
        try:
            error_getter = getattr(api_client, "get_last_error", None)
            provider_error = error_getter() if callable(error_getter) else None
        except Exception:
            provider_error = None

        return build_llm_empty_response_diagnostics(
            messages=messages,
            raw_response=raw_response,
            model_config=getattr(self, "model_config", None),
            provider_error=provider_error,
            handler=getattr(api_client, "client_handler", None),
        )

    def _handler_has_pending_tool_call(self, api_client: APIClient) -> bool:
        """Return whether the active handler captured a tool call to execute."""
        try:
            return handler_has_pending_tool_call(api_client)
        except Exception:
            logger.debug("Failed to check handler for pending tool call", exc_info=True)
            return False

    async def _provider_failure(
        self, cm: ConversationManager, exc: LLMProviderError | LLMEmptyResponseError
    ) -> dict[str, Any]:
        """Report a failed turn separately from the assistant transcript."""
        failure = failure_result(exc)
        error = failure["error"]
        logger.warning(
            "Provider failure category=%s diagnostic_id=%s recoverable=%s",
            error["category"],
            error["diagnostic_id"],
            failure["recoverable"],
        )
        await emit_provider_event(
            getattr(cm, "core", None),
            "provider.error",
            {**error, "recoverable": failure["recoverable"]},
            session_id=self._conversation_session_id(cm),
            agent_id=self.current_agent_id,
        )
        return failure

    async def _call_llm_with_retry(
        self,
        api_client: APIClient,
        messages: List[Dict[str, Any]],
        streaming: Optional[bool],
        stream_callback: Optional[Callable],
        extra_kwargs: Dict[str, Any],
        *,
        cm: ConversationManager | None = None,
        agent_id: str | None = None,
    ) -> str:
        """Run one provider step with bounded, observable recovery.

        Args:
            api_client: The API client to use
            messages: Formatted conversation messages
            streaming: Whether to use streaming
            stream_callback: Optional callback for streaming chunks
            extra_kwargs: Additional kwargs (tools, tool_choice, etc.)
            cm: Active request's scoped conversation manager.
            agent_id: Agent whose uncommitted stream should be discarded.

        Returns:
            Assistant response text

        Raises:
            LLMEmptyResponseError: If response is empty after retry
        """
        request_id, session_id = self._trace_request_fields()
        started = time.perf_counter()
        reset_usage = getattr(self, "_reset_provider_attempt_usage", None)
        if callable(reset_usage):
            reset_usage()
        record_usage = getattr(self, "_record_provider_attempt_usage", None)
        runtime_model_getter = getattr(self, "_get_runtime_model_config", None)
        runtime_model_config = (
            runtime_model_getter()
            if callable(runtime_model_getter)
            else getattr(self, "model_config", None)
        )

        async def before_retry(notice: RetryNotice) -> None:
            if cm is None:
                return
            self._persist_llm_request_lifecycle(cm, api_client)
            self._abort_streaming_response(cm, streaming, agent_id=agent_id)
            await emit_provider_event(
                getattr(cm, "core", None),
                "provider.retry",
                retry_properties(notice),
                session_id=self._conversation_session_id(cm),
                agent_id=agent_id,
            )

        _trace_log_info(
            "engine.llm_attempt.start request=%s session=%s model=%s provider=%s "
            "streaming=%s messages=%s tools=%s",
            request_id,
            session_id or "unknown",
            getattr(getattr(api_client, "model_config", None), "model", None),
            getattr(getattr(api_client, "model_config", None), "provider", None),
            streaming,
            len(messages),
            len(extra_kwargs.get("tools", []))
            if isinstance(extra_kwargs.get("tools"), list)
            else 0,
        )
        try:
            response = await call_llm_with_retry(
                api_client=api_client,
                messages=messages,
                streaming=streaming,
                stream_callback=stream_callback,
                extra_kwargs=extra_kwargs,
                model_config=runtime_model_config,
                usage_callback=(record_usage if callable(record_usage) else None),
                retry_policy=ProviderRetryPolicy.for_client(
                    api_client, runtime_model_config, getattr(self, "settings", None)
                ),
                on_retry=before_retry,
            )
            lifecycle = None
            lifecycle_getter = getattr(api_client, "get_last_request_lifecycle", None)
            if callable(lifecycle_getter):
                try:
                    lifecycle = lifecycle_getter()
                except Exception:
                    lifecycle = None
            usage = self._extract_usage_from_api_client(api_client)
            _trace_log_info(
                "engine.llm_attempt.done request=%s session=%s duration_ms=%.2f "
                "response_len=%s pending_tool_call=%s status=%s finish_reason=%s "
                "usage=%s",
                request_id,
                session_id or "unknown",
                (time.perf_counter() - started) * 1000,
                len(response or ""),
                self._handler_has_pending_tool_call(api_client),
                getattr(getattr(lifecycle, "status", None), "value", None),
                getattr(getattr(lifecycle, "finish_reason", None), "value", None),
                usage,
            )
            return response
        except LLMEmptyResponseError as exc:
            _trace_log_info(
                "engine.llm_attempt.empty request=%s session=%s duration_ms=%.2f "
                "diagnostic_id=%s",
                request_id,
                session_id or "unknown",
                (time.perf_counter() - started) * 1000,
                exc.diagnostic_id,
            )
            raise
        except LLMProviderError as exc:
            lifecycle = None
            lifecycle_getter = getattr(api_client, "get_last_request_lifecycle", None)
            if callable(lifecycle_getter):
                try:
                    lifecycle = lifecycle_getter()
                except Exception:
                    lifecycle = None
            _trace_log_info(
                "engine.llm_attempt.error request=%s session=%s duration_ms=%.2f "
                "retryable=%s category=%s status=%s diagnostic_id=%s",
                request_id,
                session_id or "unknown",
                (time.perf_counter() - started) * 1000,
                exc.retryable,
                getattr(getattr(exc, "error", None), "category", None),
                getattr(getattr(lifecycle, "status", None), "value", None),
                exc.diagnostic_id,
            )
            raise

    def _persist_llm_request_lifecycle(
        self,
        cm: ConversationManager,
        api_client: APIClient,
    ) -> None:
        """Persist latest provider request lifecycle on the active session."""

        getter = getattr(api_client, "get_last_request_lifecycle", None)
        if not callable(getter):
            return
        try:
            lifecycle = getter()
        except Exception:
            logger.debug("Failed to read provider request lifecycle", exc_info=True)
            return
        if lifecycle is None:
            return

        session = None
        session_getter = getattr(cm, "get_current_session", None)
        if callable(session_getter):
            try:
                session = session_getter()
            except Exception:
                logger.debug("Failed to get current session", exc_info=True)
                session = None
        if session is None:
            conversation = getattr(cm, "conversation", None)
            session = getattr(conversation, "session", None)
        if session is None:
            return

        try:
            add_lifecycle = getattr(session, "add_llm_request_lifecycle", None)
            if callable(add_lifecycle):
                add_lifecycle(lifecycle)
                return

            record = (
                lifecycle.to_dict()
                if hasattr(lifecycle, "to_dict") and callable(lifecycle.to_dict)
                else lifecycle
            )
            if not isinstance(record, dict):
                return
            metadata = getattr(session, "metadata", None)
            if isinstance(metadata, dict):
                records = metadata.setdefault("llm_request_lifecycles", [])
                if isinstance(records, list):
                    records.append(dict(record))
        except Exception:
            logger.debug("Failed to persist provider request lifecycle", exc_info=True)

    async def _handle_responses_tool_call(
        self,
        api_client: APIClient,
        tool_manager,
        cm: ConversationManager,
    ) -> Optional[Dict[str, Any]]:
        """Handle Responses API tool_call if one was triggered.

        Args:
            api_client: The API client (to get tool_call info from handler)
            tool_manager: Tool manager to execute the tool
            cm: Conversation manager to persist result

        Returns:
            Action result dict if tool was executed, None otherwise
        """
        results = await self._handle_responses_tool_calls(
            api_client,
            tool_manager,
            cm,
        )
        return results[0] if results else None

    def _resolve_tool_output_max_chars(self) -> Optional[int]:
        """Resolve the per-tool model-visible output cap.

        Non-positive values (<= 0) disable truncation and expose full tool
        output to the model.
        """

        raw_value = os.environ.get("PENGUIN_TOOL_OUTPUT_MAX_CHARS")
        if raw_value is None:
            from penguin.core_runtime.elastic_cores import elastic_cores_enabled
            from penguin.tools.tool_profile import active_tool_profile

            if elastic_cores_enabled() or active_tool_profile() == "core":
                return min(DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS, 24_000)
            return DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid PENGUIN_TOOL_OUTPUT_MAX_CHARS=%r; using default %s",
                raw_value,
                DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS,
            )
            return DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS
        if value <= 0:
            logger.info(
                "PENGUIN_TOOL_OUTPUT_MAX_CHARS=%s disables tool output truncation; "
                "full tool output will be model-visible",
                raw_value,
            )
            return None
        return value

    def _tool_output_artifact_dir(self, cm: ConversationManager) -> Optional[Path]:
        """Return the workspace-local artifact directory for tool outputs."""

        try:
            session = (
                cm.get_current_session() if hasattr(cm, "get_current_session") else None
            )
            session_id = str(getattr(session, "id", "") or "unknown").strip()
            workspace_path = getattr(cm, "workspace_path", None)
            if workspace_path is None:
                return None
            return artifact_directory(workspace_path, session_id)
        except (OSError, TypeError, ValueError, RuntimeError):
            logger.debug(
                "Failed to resolve tool output artifact directory", exc_info=True
            )
            return None

    def _tool_execution_policy(
        self,
        cm: ConversationManager,
        *,
        max_calls: Optional[int] = None,
        catch_exceptions: bool = False,
    ) -> ToolExecutionPolicy:
        """Build the conservative serial tool execution policy."""

        max_output_chars = self._resolve_tool_output_max_chars()
        return ToolExecutionPolicy(
            max_calls=max_calls,
            catch_exceptions=catch_exceptions,
            max_output_chars=max_output_chars,
            artifact_dir=(
                self._tool_output_artifact_dir(cm)
                if max_output_chars is not None
                else None
            ),
        )

    async def _handle_responses_tool_calls(
        self,
        api_client: APIClient,
        tool_manager,
        cm: ConversationManager,
        *,
        eager_dispatcher: Optional[EagerReadDispatcher] = None,
    ) -> List[Dict[str, Any]]:
        """Handle all pending Responses API tool calls.

        Args:
            api_client: The API client (to get tool_call info from handler)
            tool_manager: Tool manager to execute the tools
            cm: Conversation manager to persist results

        Returns:
            Action result dicts for executed tools.
        """
        # For tool-only turns (response_len == 0), persist a dedicated empty
        # assistant turn holder before add_action_result runs so tool_calls do
        # not mutate an earlier assistant message and bust the prompt KV cache.
        def prepare_turn() -> None:
            conv = getattr(cm, "conversation", None)
            session = getattr(conv, "session", None)
            msgs = getattr(session, "messages", None)
            if (
                isinstance(msgs, list)
                and callable(getattr(conv, "add_message", None))
                and (not msgs or getattr(msgs[-1], "role", None) != "assistant")
            ):
                conv.add_message(
                    role="assistant",
                    content="",
                    category=MessageCategory.DIALOG,
                    metadata={"tool_only_turn": True},
                )

        emit_elastic_event = None
        core_ref = getattr(cm, "core", None)
        if core_ref is not None and callable(getattr(core_ref, "emit_ui_event", None)):
            from penguin.system.execution_context import get_current_execution_context
            from penguin.system.runtime_events import wrap_opencode_event

            exec_ctx = get_current_execution_context()
            default_sid = (
                (exec_ctx.session_id or exec_ctx.conversation_id)
                if exec_ctx is not None
                else getattr(getattr(cm, "conversation", None), "session_id", None)
            )
            default_dir = exec_ctx.directory if exec_ctx is not None else None

            async def _emit_elastic(
                event_type: str, properties: Dict[str, Any]
            ) -> None:
                await core_ref.emit_ui_event(
                    "opencode_event",
                    wrap_opencode_event(
                        event_type,
                        properties,
                        default_session_id=default_sid,
                        default_directory=default_dir,
                    ),
                )

            emit_elastic_event = _emit_elastic

        return await execute_pending_tool_calls(
            api_client=api_client,
            tool_manager=tool_manager,
            prepare_turn=prepare_turn,
            deliveries=ToolDeliveries.for_conversation(
                getattr(cm, "conversation", None)
            ),
            prefetched_calls=(
                eager_dispatcher.calls if eager_dispatcher is not None else None
            ),
            persist_tool_call_record=lambda tool_call: self._persist_tool_call_record(
                cm,
                tool_call,
            ),
            persist_tool_result_record=lambda tool_call, tool_result: (
                self._persist_tool_result_record(
                    cm,
                    tool_call,
                    tool_result,
                )
            ),
            execution_policy=self._tool_execution_policy(
                cm,
                catch_exceptions=True,
            ),
            persist_action_result=lambda action_result, tool_context: (
                cm.add_action_result(
                    action_type=action_result["action"],
                    result=action_result["result"],
                    status=action_result["status"],
                    tool_call_id=tool_context.get("tool_call_id"),
                    tool_arguments=tool_context.get("tool_arguments"),
                )
            ),
            emit_action_start=(
                (lambda payload: cm.core.emit_ui_event("action", payload))
                if hasattr(cm, "core") and cm.core
                else None
            ),
            emit_action_result=(
                (lambda payload: cm.core.emit_ui_event("action_result", payload))
                if hasattr(cm, "core") and cm.core
                else None
            ),
            emit_tool_timeline=lambda action_result: self._emit_tool_event(
                cm, action_result
            ),
            persist_image_artifacts=lambda action_result: (
                self._persist_tool_image_artifacts(cm, action_result)
            ),
            eager_prefetched=(
                eager_dispatcher.prefetched if eager_dispatcher is not None else None
            ),
            arbiter=(
                eager_dispatcher.arbiter if eager_dispatcher is not None else None
            ),
            emit_elastic_event=emit_elastic_event,
        )

    def _persist_record(
        self,
        cm: ConversationManager,
        session_method_name: str,
        record_factory: Callable[..., Any],
        *args: Any,
    ) -> None:
        """Persist one lightweight record on the current session."""

        try:
            session = (
                cm.get_current_session() if hasattr(cm, "get_current_session") else None
            )
            add_record = getattr(session, session_method_name, None)
            if callable(add_record):
                add_record(record_factory(*args))
        except Exception as exc:
            logger.warning("Failed to persist %s record: %s", session_method_name, exc)

    def _checkpoint_openai(self, cm: ConversationManager, response_id: str) -> None:
        """Record the retrieval handle before polling, without storing provider output."""
        session = self._conversation_session(cm)
        session.metadata["openai_background_id"] = response_id
        cm.conversation._openai_background_id = response_id
        if not cm.conversation.session_manager.save_session(session):
            raise RuntimeError(f"Could not checkpoint OpenAI response {response_id}")

    def _persist_tool_call_record(
        self,
        cm: ConversationManager,
        tool_call: ToolCall,
    ) -> None:
        """Persist one lightweight tool-call record on the current session."""

        if isinstance(getattr(getattr(cm, "conversation", None), "_openai_background_id", None), str):
            session = self._conversation_session(cm)
            if any(r.get("call_id") == tool_call.id for r in session.tool_call_records):
                raise RuntimeError(f"Refusing to repeat background tool call {tool_call.id}")
            session.add_tool_call_record(tool_call_record_from_tool_call(tool_call))
            if not cm.conversation.session_manager.save_session(session):
                raise RuntimeError("Could not checkpoint background tool before execution")
            return
        self._persist_record(
            cm,
            "add_tool_call_record",
            tool_call_record_from_tool_call,
            tool_call,
        )

    def _persist_tool_result_record(
        self,
        cm: ConversationManager,
        tool_call: ToolCall,
        tool_result: ToolResult,
    ) -> None:
        """Persist one lightweight tool-result record on the current session."""

        if isinstance(getattr(getattr(cm, "conversation", None), "_openai_background_id", None), str):
            session = self._conversation_session(cm)
            session.add_tool_result_record(
                tool_result_record_from_tool_result(tool_result, tool_call=tool_call)
            )
            if not cm.conversation.session_manager.save_session(session):
                raise RuntimeError("Could not checkpoint background tool result")
            return
        self._persist_record(
            cm,
            "add_tool_result_record",
            lambda result, call: tool_result_record_from_tool_result(
                result,
                tool_call=call,
            ),
            tool_result,
            tool_call,
        )

    def _persist_tool_image_artifacts(
        self, cm: ConversationManager, action_result: Dict[str, Any]
    ) -> None:
        """Persist image artifacts from native tool results as visible images."""

        artifacts = image_artifacts_from_action_result(action_result)
        if not artifacts:
            return

        conversation = getattr(cm, "conversation", None)
        if conversation is None or not hasattr(conversation, "add_message"):
            return

        for artifact in artifacts:
            image_path = artifact.get("image_path")
            if not isinstance(image_path, str) or not image_path.strip():
                continue
            source_action = artifact.get("source_action") or action_result.get("action")
            content = [
                {
                    "type": "text",
                    "text": (
                        f"Image artifact from {source_action}: {image_path}. "
                        "Use this image for the next response."
                    ),
                },
                {"type": "image_url", "image_path": image_path},
            ]
            try:
                conversation.add_message(
                    "user",
                    content,
                    MessageCategory.SYSTEM_OUTPUT,
                    {
                        "type": "tool_image_artifact",
                        "action": source_action,
                        "filepath": image_path,
                    },
                    message_type="action",
                )
            except Exception as exc:
                logger.warning("Failed to persist tool image artifact: %s", exc)

    async def _emit_tool_event(
        self, cm: ConversationManager, action_result: Dict[str, Any]
    ) -> None:
        """Emit UI event for tool execution result.

        Args:
            cm: Conversation manager (to access core for event emission)
            action_result: Dict with 'action', 'result', 'status' keys
        """
        if not hasattr(cm, "core") or not cm.core:
            return

        try:
            # Check config to see if tool results should be hidden
            from penguin.config import config

            hide_tool_results = False
            if isinstance(config, dict):
                cli_config = config.get("cli", {})
                display_config = cli_config.get("display", {})
                hide_tool_results = display_config.get("hide_tool_results", False)

            if hide_tool_results:
                return

            # Emit tool event for chronological timeline display
            await cm.core.emit_ui_event(
                "tool",
                {
                    "id": f"{action_result['action']}-{int(time.time() * 1000)}",
                    "phase": "end",
                    "action": action_result["action"],
                    "ts": int(time.time() * 1000),
                    "status": action_result.get("status", "completed"),
                    "result": str(action_result["result"])[
                        :200
                    ],  # Truncate for display
                },
            )
            await asyncio.sleep(0.01)  # Yield control to allow UI to render

        except Exception as e:
            logger.warning(f"Failed to emit tool result UI event: {e}")

    def _build_reasoning_fallback_note(self, api_client: Any) -> Optional[str]:
        """Return a fallback note when reasoning ran but no visible summary exists."""
        return build_reasoning_fallback_note(
            api_client,
            usage=self._extract_usage_from_api_client(api_client),
        )

    def _response_stream_scope(
        self, cm: ConversationManager, agent_id: str | None
    ) -> StreamScope:
        """Reuse the original request identity even after a session switch."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None and run_state.stream_scope is not None:
            return run_state.stream_scope
        return resolve_stream_scope(
            conversation_manager=cm,
            execution_context=get_current_execution_context(),
            agent_id=agent_id or self.current_agent_id or self.default_agent_id,
            fallback_session_id=self._conversation_session_id(cm),
        )

    async def _inject_reasoning_fallback_note(
        self,
        cm: ConversationManager,
        api_client: Any,
        *,
        agent_id: Optional[str],
        session_id: Optional[str],
        conversation_id: Optional[str] = None,
    ) -> None:
        """Inject fallback reasoning text into the active stream before finalize."""

        note = self._build_reasoning_fallback_note(api_client)
        if not note:
            return
        if not hasattr(cm, "core") or not cm.core:
            return

        request_id, request_session_id = self._trace_request_fields()
        _trace_log_info(
            "engine.reasoning.fallback request=%s session=%s agent=%s note=%r",
            request_id,
            request_session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            note,
        )

        await cm.core._handle_stream_chunk(
            note,
            message_type="reasoning",
            agent_id=agent_id or self.current_agent_id,
            session_id=session_id,
            conversation_id=conversation_id or session_id,
        )

    async def _finalize_streaming_response(
        self,
        cm: ConversationManager,
        assistant_response: str,
        streaming: Optional[bool],
        agent_id: Optional[str] = None,
        api_client: Optional[Any] = None,
    ) -> str:
        """Finalize streaming response and persist to conversation.

        Args:
            cm: Conversation manager
            assistant_response: Current response text
            streaming: Whether streaming was used

        Returns:
            Finalized response text (may be updated from streaming buffer)
        """
        request_id, request_session_id = self._trace_request_fields()
        _trace_log_info(
            "engine.stream.finalize.start request=%s session=%s agent=%s conv_session=%s streaming=%s response_len=%s",
            request_id,
            request_session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "unknown",
            streaming,
            len(assistant_response or ""),
        )
        # Each provider turn owns its own commit. Consecutive turns may emit
        # identical text and must retain separate native tool call groups.
        finalizer = getattr(
            getattr(cm, "core", None), "finalize_streaming_message", None
        )
        finalized = None
        scope = self._response_stream_scope(cm, agent_id)
        if streaming and callable(finalizer):
            try:
                await self._inject_reasoning_fallback_note(
                    cm,
                    api_client,
                    agent_id=scope.agent_id,
                    session_id=scope.session_id,
                    conversation_id=scope.conversation_id,
                )
                finalize_kwargs: Dict[str, Any] = {
                    "agent_id": scope.agent_id,
                    "session_id": scope.session_id,
                    "conversation_id": scope.conversation_id,
                }
                try:
                    sig = inspect.signature(finalizer)
                except (TypeError, ValueError):
                    pass
                else:
                    store = getattr(cm.conversation, "session_manager", None)
                    if "target_conversation" in sig.parameters and callable(
                        getattr(type(store), "require_writable_session", None)
                    ):
                        store.require_writable_session(cm.conversation.session)
                        finalize_kwargs["target_conversation"] = cm.conversation
                    if (
                        api_client is not None
                        and handler_has_pending_tool_call(api_client)
                        and (
                            "has_pending_tool_calls" in sig.parameters
                            or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in sig.parameters.values()
                            )
                        )
                    ):
                        finalize_kwargs["has_pending_tool_calls"] = True
                finalized = finalizer(**finalize_kwargs)
            except BaseException:
                # Finalization itself can be cancelled during a reasoning
                # callback. Never append a second copy after an uncertain save.
                self._abort_streaming_response(cm, streaming, agent_id=agent_id)
                raise

        if finalized is not None:
            assistant_response = finalized.get("content") or assistant_response
        elif assistant_response or not streaming:
            # Some providers return all text without sending a single chunk.
            target = self._conversation_session_id(cm)
            if (
                scope.session_id
                and isinstance(target, str)
                and target != scope.session_id
            ):
                raise RuntimeError("Conversation changed during an assistant response")
            cm.conversation.add_assistant_message(assistant_response)

        _trace_log_info(
            "engine.stream.finalize.done request=%s session=%s agent=%s conv_session=%s response_len=%s finalized=%s",
            request_id,
            request_session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "unknown",
            len(assistant_response or ""),
            finalized is not None,
        )

        return assistant_response

    def _abort_streaming_response(
        self,
        cm: ConversationManager,
        streaming: Optional[bool],
        agent_id: Optional[str] = None,
    ) -> None:
        """Discard uncommitted stream state after a failed provider attempt."""

        if not streaming or not hasattr(cm, "core") or not cm.core:
            return
        aborter = getattr(cm.core, "abort_streaming_message", None)
        if not callable(aborter):
            return
        try:
            scope = self._response_stream_scope(cm, agent_id)
            aborter(
                agent_id=scope.agent_id,
                session_id=scope.session_id,
                conversation_id=scope.conversation_id,
            )
        except Exception:
            logger.debug(
                "Failed to abort uncommitted streaming response", exc_info=True
            )

    async def _execute_codeact_actions(
        self,
        cm: ConversationManager,
        action_executor: ActionExecutor,
        assistant_response: str,
    ) -> List[Dict[str, Any]]:
        """Parse and execute CodeAct actions from assistant response.

        Args:
            cm: Conversation manager to persist results
            action_executor: Executor for actions
            assistant_response: Response text to parse for actions

        Returns:
            List of action result dicts with 'action', 'result', 'status' keys
        """
        action_results = []

        # WALLET_GUARD: Skip action parsing if model is echoing tool results
        if assistant_response and "[Tool Result]" in assistant_response:
            logger.warning(
                f"[WALLET_GUARD] Skipping action parsing: response contains echoed '[Tool Result]' "
                f"(model confused about format, len={len(assistant_response)})"
            )
            return action_results

        actions: List[CodeActAction] = parse_action(assistant_response)
        tool_manager = getattr(action_executor, "tool_manager", None)
        metadata_getter = getattr(tool_manager, "get_tool_runtime_metadata", None)
        tool_calls = [
            tool_call_with_schedule_metadata(
                tool_call,
                metadata_getter(tool_call.name) if callable(metadata_getter) else None,
            )
            for tool_call in tool_calls_from_codeact_actions(actions)
        ]
        logger.debug(
            "[AUTO-CONTINUE FIX] Parsed %s actions from response", len(tool_calls)
        )
        if len(tool_calls) > 1:
            dropped_count = len(tool_calls) - 1
            logger.warning(
                "ActionXML response contained %s tool calls; executing the first "
                "and dropping %s because multi-call execution is disabled",
                len(tool_calls),
                dropped_count,
            )
            try:
                cm.conversation.add_message(
                    role="system",
                    content=(
                        "The previous assistant response included multiple "
                        "ActionXML tool calls. Penguin executed only the first "
                        "tool call because multi-call ActionXML execution is "
                        "disabled. Continue by issuing one complete tool call at "
                        "a time or explain the remaining work in plain text."
                    ),
                    category=MessageCategory.SYSTEM_OUTPUT,
                    metadata={
                        "type": "dropped_actionxml_calls",
                        "total_tool_calls": len(tool_calls),
                        "dropped_tool_calls": dropped_count,
                    },
                )
            except Exception:
                logger.debug(
                    "Failed to queue dropped ActionXML call note", exc_info=True
                )
        scheduled_tool_calls = tool_calls[:1]
        for tool_call in scheduled_tool_calls:
            self._persist_tool_call_record(cm, tool_call)

        async def _execute_actionxml_call(tool_call: Any) -> Any:
            return await action_executor.execute_action(tool_call.raw)

        scheduler_results = await execute_tool_calls_ordered(
            scheduled_tool_calls,
            _execute_actionxml_call,
            policy=self._tool_execution_policy(cm, max_calls=1),
        )

        for tool_call, tool_result in zip(scheduled_tool_calls, scheduler_results):
            self._persist_tool_result_record(cm, tool_call, tool_result)
            legacy_action_result = legacy_action_result_from_tool_result(tool_result)
            tool_arguments_text = (
                tool_call.arguments
                if isinstance(tool_call.arguments, str)
                else json.dumps(
                    tool_call.arguments,
                    default=str,
                    separators=(",", ":"),
                    sort_keys=True,
                )
            )
            runtime_action_result = {
                **(tool_result.structured_output or {}),
                **legacy_action_result,
                "tool_call_id": tool_call.id,
                "tool_arguments": tool_arguments_text,
                "output_hash": tool_result.output_hash,
            }
            action_results.append(runtime_action_result)

            # Persist result in conversation
            cm.add_action_result(
                action_type=legacy_action_result["action"],
                result=legacy_action_result["result"],
                status=legacy_action_result["status"],
                tool_call_id=tool_call.id,
                tool_arguments=runtime_action_result["tool_arguments"],
            )
            logger.debug(
                f"Added action result to conversation: {legacy_action_result['action']}"
            )

            # Emit UI event
            await self._emit_tool_event(cm, legacy_action_result)

            # NOTE: Removed hardcoded action_to_tool mapping (architectural violation)
            # ActionExecutor in parser.py handles CodeAct action → tool routing
            # Engine should not duplicate tool knowledge - see architecture.md

        return action_results

    def _apply_agent_mode_notice(
        self,
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Keep the plan-mode instruction in the stable system prefix."""
        execution_context = get_current_execution_context()
        if execution_context is None:
            return messages

        raw_mode = execution_context.agent_mode
        mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else None
        if mode != "plan":
            return messages

        marker = "[PENGUIN_AGENT_MODE_PLAN]"
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("role") != "system":
                continue
            content = message.get("content")
            if isinstance(content, str) and marker in content:
                return messages

        notice = (
            f"{marker} Plan mode is active for this session. You must stay read-only "
            "and avoid mutating operations. Do not attempt file writes, destructive "
            "shell commands, or process execution intended to modify state. "
            "If implementation is required, provide a plan and request build mode."
        )
        logger.info(
            "agent.mode.notice_applied mode=plan session=%s agent=%s",
            execution_context.session_id,
            execution_context.agent_id,
        )
        return [{"role": "system", "content": notice}, *messages]

    @process_session_scope
    async def _llm_step(
        self,
        *,
        tools_enabled: bool = True,
        streaming: Optional[bool] = None,
        stream_callback: Optional[Callable[[str], None]] = None,
        agent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a single LLM step: call model, handle tool calls, execute actions.

        This is a slim orchestrator that delegates to helper methods:
        - _prepare_responses_tools(): Prepare Responses API tools
        - _call_llm_with_retry(): Make LLM call with retry on empty
        - _handle_responses_tool_call(): Execute Responses API tool if triggered
        - _finalize_streaming_response(): Finalize streaming and persist message
        - _execute_codeact_actions(): Parse and execute CodeAct actions

        Args:
            tools_enabled: Whether to parse and execute CodeAct actions
            streaming: Whether to use streaming for LLM call
            stream_callback: Callback for streaming chunks
            agent_id: Target agent ID

        Returns:
            Dict with 'assistant_response' and 'action_results' keys
        """
        await ensure_child_slot()
        # Resolve components for target agent
        cm, api_client, tool_manager, action_executor = self._resolve_components(
            agent_id or self.current_agent_id
        )
        self.agent_mailbox.deliver(
            agent_id or self.current_agent_id or self.default_agent_id, cm
        )
        self.agent_mailbox.note_progress(
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "", "model_step",
        )
        # Resolve schemas first so the model's fixed input costs are reserved
        # before deciding how much history fits.
        llm_step_started = time.perf_counter()
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if streaming and run_state is not None and run_state.stream_scope is None:
            run_state.stream_scope = (
                stream_callback_scope(stream_callback)
                or self._response_stream_scope(cm, agent_id)
            )
        model_config = (
            (run_state.model_config if run_state is not None else None)
            or getattr(api_client, "model_config", None)
            or self._get_runtime_model_config()
        )
        # A schema failure must never silently enable ActionXML execution.
        codeact_enabled = tools_enabled and native_tool_format(model_config) is None
        extra_kwargs = (
            self._prepare_responses_tools(tool_manager, model_config=model_config)
            if tools_enabled
            else {}
        )
        epoch = None
        replay = None
        if run_state is not None:
            key = (id(cm.conversation), self._conversation_session_id(cm) or "")
            epoch = run_state.context_epochs.setdefault(key, ContextEpoch())
            target = agent_id or self.current_agent_id or self.default_agent_id
            routing_key = (*key, target)
            if getattr(model_config, "provider", None) == "openrouter":
                replay_key = (*routing_key, str(getattr(model_config, "model", "")))
                replay = run_state.openrouter_replay.get(replay_key)
                if replay is None or replay.client is not api_client:
                    replay = OpenRouterReplay(api_client)
                    run_state.openrouter_replay[replay_key] = replay
        packet = build_context_packet(
            cm.conversation,
            api_client=api_client,
            model_config=model_config,
            tool_kwargs=extra_kwargs,
            apply_notice=self._apply_agent_mode_notice,
            epoch=epoch,
            replay=replay,
            artifact_dir=self._tool_output_artifact_dir(cm),
        )
        messages = packet.messages
        if isinstance(cm, _ScopedConversationManager):
            cm._request_window = packet.window
        request_id, session_id = self._trace_request_fields()
        last_message = messages[-1] if messages else {}
        last_preview = "<redacted>"
        if _context_previews_enabled():
            last_preview = self._trace_preview(
                last_message.get("content", "")
                if isinstance(last_message, dict)
                else ""
            )
        _trace_log_info(
            "engine.llm_step.start request=%s session=%s agent=%s cm=%s conv=%s conv_session=%s msgs=%s last_role=%s last_preview=%r streaming=%s tools=%s",
            request_id,
            session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            hex(id(cm)),
            hex(id(getattr(cm, "conversation", None)))
            if getattr(cm, "conversation", None) is not None
            else "none",
            self._conversation_session_id(cm) or "unknown",
            len(messages),
            last_message.get("role") if isinstance(last_message, dict) else None,
            last_preview,
            streaming,
            tools_enabled,
        )
        self._log_context_snapshot(
            cm,
            messages,
            request_id=request_id,
            session_id=session_id,
            agent_id=agent_id,
        )

        tool_schema_count = (
            len(extra_kwargs.get("tools", []))
            if isinstance(extra_kwargs.get("tools"), list)
            else 0
        )
        _trace_log_info(
            "engine.llm_step.tools_prepared request=%s session=%s agent=%s schemas=%s "
            "tool_choice=%s",
            request_id,
            session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            tool_schema_count,
            extra_kwargs.get("tool_choice"),
        )

        if run_state is not None and epoch is not None:
            prefix = run_state.request_prefixes.setdefault(key, RequestPrefix())
            _trace_log_info(
                "engine.context.prefix epoch=%s reason=%s diagnostics=%s",
                epoch.generation,
                epoch.reason,
                prefix.compare(messages, extra_kwargs),
            )

        # Step 2: Call LLM with retry on empty response
        try:
            provider_started = time.perf_counter()
            routing = None
            if run_state is not None:
                routing = run_state.codex_routing.setdefault(
                    routing_key, CodexRouting(session_id=routing_key[1])
                )
                if routing.session_id and getattr(model_config, "provider", None) == "openai":
                    if hasattr(cm.conversation, "_openai_background_id"):
                        cm.conversation._openai_background_id = None
                    owner = getattr(cm, "_replay_owner", cm.conversation)
                    if hasattr(owner, "__dict__"):
                        states = vars(owner).setdefault("_openai_replay", {})
                        key = (routing.session_id, target)
                        if key not in states:
                            states.clear()
                            states[key] = Continuation()
                        routing.continuation = states[key]
                    routing.socket_key = f"{id(self)}:{target}:{routing.session_id}"
                    if run_state.openai_spending is None:
                        run_state.openai_spending = Spending()
                    routing.spending = run_state.openai_spending
                    routing.checkpoint = lambda response_id: self._checkpoint_openai(cm, response_id)
            eager_dispatcher: Optional[EagerReadDispatcher] = None
            eager_accumulator = None
            if (
                tools_enabled
                and streaming
                and eager_tool_calls_enabled(getattr(self, "settings", None))
            ):
                handler_for_eager = getattr(api_client, "client_handler", None)
                acc = getattr(handler_for_eager, "_tool_calls", None)
                if acc is not None and callable(getattr(acc, "set_on_call_ready", None)):
                    eager_dispatcher = EagerReadDispatcher(
                        tool_manager=tool_manager,
                        policy=self._tool_execution_policy(cm, catch_exceptions=True),
                        deliveries=ToolDeliveries.for_conversation(cm.conversation),
                    )
                    acc.set_on_call_ready(eager_dispatcher.on_call_ready)
                    eager_accumulator = acc

            routing_token = CURRENT_CODEX_ROUTING.set(routing)
            try:
                assistant_response = await self._call_llm_with_retry(
                    api_client,
                    messages,
                    streaming,
                    stream_callback,
                    extra_kwargs,
                    cm=cm,
                    agent_id=agent_id or self.current_agent_id,
                )
                if is_identifier_only_reply(
                    assistant_response, self._conversation_session_id(cm), messages
                ):
                    if not tools_enabled or not self._handler_has_pending_tool_call(
                        api_client
                    ):
                        raise LLMEmptyResponseError(
                            "Identifier-only assistant continuation",
                            diagnostics={"identifier_only": True},
                        )
                    # Preserve a valid native tool turn without committing its
                    # spurious preamble from either the buffer or return value.
                    self._abort_streaming_response(
                        cm, streaming, agent_id=agent_id or self.current_agent_id
                    )
                    assistant_response = ""
                if replay is not None:
                    get_result = getattr(api_client, "get_last_response_result", None)
                    if callable(get_result):
                        replay.record(get_result())
            except BaseException:
                if eager_dispatcher is not None:
                    eager_dispatcher.cancel_all()
                raise
            finally:
                if eager_accumulator is not None:
                    eager_accumulator.set_on_call_ready(None)
                CURRENT_CODEX_ROUTING.reset(routing_token)
            handler = getattr(api_client, "client_handler", None)
            finish_reason_getter = getattr(handler, "get_last_finish_reason", None)
            finish_reason = None
            if callable(finish_reason_getter):
                try:
                    finish_reason = finish_reason_getter()
                except Exception:
                    logger.debug("Failed to read provider finish reason", exc_info=True)
            provider_duration_ms = (time.perf_counter() - provider_started) * 1000
            from penguin.telemetry.trace_v1 import (
                TraceV1Record,
                emit_trace_v1,
                trace_v1_enabled,
            )

            usage_getter = getattr(handler, "get_last_usage", None)
            step_usage_dict = usage_getter() if callable(usage_getter) else {}
            step_usage_dict = (
                step_usage_dict if isinstance(step_usage_dict, dict) else {}
            )
            if trace_v1_enabled():
                in_tok = int(step_usage_dict.get("input_tokens") or 0)
                out_tok = int(step_usage_dict.get("output_tokens") or 0)
                cache_read = int(step_usage_dict.get("cache_read_tokens") or 0)
                emit_trace_v1(
                    TraceV1Record(
                        kind="llm_turn",
                        session_id=str(session_id or ""),
                        request_id=str(request_id or ""),
                        provider=str(getattr(model_config, "provider", "") or ""),
                        model=str(getattr(model_config, "model", "") or ""),
                        exec_ms=round(provider_duration_ms, 2),
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cache_read_tokens=cache_read,
                        cache_hit_ratio=round(
                            (cache_read / in_tok) if in_tok > 0 else 0.0, 4
                        ),
                        status="completed",
                        outcome=str(finish_reason or ""),
                    )
                )
            _trace_log_info(
                "engine.llm_step.provider_done request=%s session=%s agent=%s "
                "duration_ms=%.2f response_len=%s pending_tool_call=%s",
                request_id,
                session_id or "unknown",
                agent_id or self.current_agent_id or self.default_agent_id,
                provider_duration_ms,
                len(assistant_response or ""),
                self._handler_has_pending_tool_call(api_client),
            )
        except BaseException:
            # Any failure here, including cancellation, leaves an uncommitted
            # stream buffer behind. Discard it whatever the cause.
            self._abort_streaming_response(
                cm,
                streaming,
                agent_id=agent_id or self.current_agent_id,
            )
            raise
        finally:
            self._persist_llm_request_lifecycle(cm, api_client)

        # Step 3: Finalize streaming response and persist message.
        # This must happen before Responses tool execution so any provider
        # preamble text is attached to the current assistant turn before the
        # tool result is persisted against it.
        finalize_started = time.perf_counter()
        assistant_response = await self._finalize_streaming_response(
            cm,
            assistant_response,
            streaming,
            agent_id=agent_id or self.current_agent_id,
            api_client=api_client,
        )
        # Stream live per-step usage/cost to the TUI header on every turn so
        # multi-turn runs don't stay stuck at $0.00 until the final message.
        if step_usage_dict and (
            step_usage_dict.get("total_tokens")
            or step_usage_dict.get("input_tokens")
            or step_usage_dict.get("cost")
        ):
            core_ref = getattr(cm, "core", None)
            apply_usage = getattr(
                core_ref, "_apply_opencode_usage_to_latest_message", None
            )
            if callable(apply_usage):
                try:
                    await apply_usage(session_id, step_usage_dict, accumulate=True)
                    setattr(cm, "_live_step_usage_applied", True)
                except Exception:
                    logger.debug("Live step usage update skipped", exc_info=True)
        # Keep Phase B ElasticBudgetGovernor aligned with live primary C0 spend & turns.
        try:
            from penguin.core_runtime.elastic_cores import elastic_llm_cores_enabled

            if elastic_llm_cores_enabled():
                from penguin.core_runtime.elastic_governor import get_session_governor

                gov = get_session_governor(session_id or "default")
                step_cost = float((step_usage_dict or {}).get("cost") or 0.0)
                if step_cost > 0.0:
                    gov.record_primary_cost(step_cost)
                gov.tick_turn()
        except Exception:
            logger.debug("Elastic governor step tick skipped", exc_info=True)
        _trace_log_info(
            "engine.llm_step.finalize_timing request=%s session=%s agent=%s "
            "duration_ms=%.2f response_len=%s",
            request_id,
            session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            (time.perf_counter() - finalize_started) * 1000,
            len(assistant_response or ""),
        )

        # Step 4: Handle Responses API tool_calls if they were triggered
        responses_tools_started = time.perf_counter()
        responses_action_results = (
            await self._handle_responses_tool_calls(
                api_client,
                tool_manager,
                cm,
                eager_dispatcher=eager_dispatcher,
            )
            if tools_enabled
            else []
        )
        _trace_log_info(
            "engine.llm_step.responses_tools_done request=%s session=%s agent=%s "
            "duration_ms=%.2f actions=%s names=%s",
            request_id,
            session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            (time.perf_counter() - responses_tools_started) * 1000,
            len(responses_action_results),
            [
                result.get("action")
                for result in responses_action_results
                if isinstance(result, dict)
            ],
        )

        # Step 5: Execute CodeAct actions if enabled
        action_results = list(responses_action_results)
        if codeact_enabled and not responses_action_results:
            codeact_started = time.perf_counter()
            action_results.extend(
                await self._execute_codeact_actions(
                    cm, action_executor, assistant_response
                )
            )
            _trace_log_info(
                "engine.llm_step.codeact_tools_done request=%s session=%s agent=%s "
                "duration_ms=%.2f actions=%s names=%s",
                request_id,
                session_id or "unknown",
                agent_id or self.current_agent_id or self.default_agent_id,
                (time.perf_counter() - codeact_started) * 1000,
                len(action_results),
                [
                    result.get("action")
                    for result in action_results
                    if isinstance(result, dict)
                ],
            )

        usage = self._consume_provider_attempt_usage()
        if not usage:
            usage = self._extract_usage_from_api_client(api_client)
        _trace_log_info(
            "engine.llm_step.done request=%s session=%s agent=%s conv_session=%s "
            "duration_ms=%.2f response_len=%s actions=%s usage=%s",
            request_id,
            session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "unknown",
            (time.perf_counter() - llm_step_started) * 1000,
            len(assistant_response or ""),
            len(action_results),
            usage,
        )

        self.agent_mailbox.note_progress(
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "", "step_completed",
        )

        # Note: cm.save() removed - caller (run_response/run_task) handles persistence
        # This avoids redundant saves per iteration

        return {
            "assistant_response": assistant_response,
            "action_results": action_results,
            "usage": usage,
            "finish_reason": finish_reason,
            "codeact_enabled": codeact_enabled,
        }

    async def _llm_stream(self, prompt: str, *, agent_id: Optional[str] = None):
        """Helper to stream chunks to caller."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        done = object()

        async def run() -> None:
            try:
                # Prepare conversation
                cm, api_client, _tm, _ae = self._resolve_components(
                    agent_id or self.current_agent_id
                )
                cm.conversation.prepare_conversation(prompt)

                # Queue chunks directly so they keep their order and cannot
                # land after the end marker.
                def _cb(chunk: str, *_args: Any, **_kwargs: Any) -> None:
                    queue.put_nowait(chunk)

                # Call provider with streaming enabled
                packet = build_context_packet(
                    cm.conversation,
                    api_client=api_client,
                    model_config=getattr(api_client, "model_config", None),
                    tool_kwargs={},
                    apply_notice=self._apply_agent_mode_notice,
                    artifact_dir=self._tool_output_artifact_dir(cm),
                )
                full_response = await api_client.get_response(
                    packet.messages,
                    stream=True,
                    stream_callback=_cb,
                )

                # Persist full assistant response now that streaming done
                # add_assistant_message automatically strips action tags
                cm.conversation.add_assistant_message(full_response)
                cm.save()
            finally:
                # Always end the stream, including when the provider fails.
                queue.put_nowait(done)

        producer = loop.create_task(run())
        try:
            while True:
                chunk = await queue.get()
                if chunk is done:
                    break
                yield chunk
            # Surface a provider failure to the consumer.
            await producer
        finally:
            if not producer.done():
                producer.cancel()

    async def _check_stop(self) -> bool:
        for cond in self.stop_conditions:
            if await cond.should_stop(self):
                logger.info("Engine stopping due to %s", cond.__class__.__name__)
                return True
        return False

    # ------------------------------------------------------------------
    # Convenience: explicit per-agent single-turn helper
    # ------------------------------------------------------------------
    async def run_agent_turn(
        self,
        agent_id: str,
        prompt: str,
        *,
        image_path: Optional[str] = None,
        tools_enabled: bool = True,
        streaming: Optional[bool] = None,
        stream_callback: Optional[Callable[[str], None]] = None,
    ):
        return await self.run_single_turn(
            prompt,
            image_paths=[image_path] if image_path else None,
            tools_enabled=tools_enabled,
            streaming=streaming,
            stream_callback=stream_callback,
            agent_id=agent_id,
        )
