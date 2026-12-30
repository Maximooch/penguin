"""Engine settings, iteration state and per-request lifetime."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from penguin.llm.contracts import stable_payload_hash
from penguin.llm.provider_turn import ProviderRunState
from penguin.tools.inspection_progress import (
    InspectionProgress,
    allow_repeated_tool_use,
)
from penguin.tools.process_wait import ProcessWaitGuard
from penguin.tools.runtime import ToolLoopIdentity, tool_results_loop_identity

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from penguin.core_runtime.stream_scope import StreamScope
    from penguin.engine import Engine
    from penguin.llm.api_client import APIClient
    from penguin.system.context_epoch import ContextEpoch
    from penguin.system.conversation_manager import ConversationManager
    from penguin.system.request_prefix import RequestPrefix
    from penguin.tools import ToolManager
    from penguin.utils.parser import ActionExecutor

__all__ = [
    "EngineAgent",
    "EngineRunState",
    "EngineSettings",
    "ExternalCallbackStop",
    "LoopConfig",
    "LoopState",
    "ResourceSnapshot",
    "StopCondition",
    "TokenBudgetStop",
    "WallClockStop",
]


@dataclass
class ResourceSnapshot:
    """Represents resource usage at a point in time."""

    tokens_prompt: int = 0
    tokens_completion: int = 0
    wall_clock_sec: float = 0.0


@dataclass
class LoopConfig:
    """Configuration shared by response and task iterations.

    This dataclass captures the differences between the two modes, allowing
    a single loop implementation to serve both entry points.
    """

    # Mode identifier for logging
    mode: str  # "response" or "task"

    # Termination signal - which action name triggers explicit completion
    termination_action: str  # "finish_response" or "finish_task"

    # Termination phrases for non-action completion hints when applicable
    completion_phrases: list[str] | None = None

    # Streaming configuration
    streaming: bool = True
    stream_callback: Callable[[str], None] | None = None

    # Whether to reset/finalize streaming state between iterations
    manage_streaming_state: bool = False

    # How to save conversation (sync vs async)
    async_save: bool = False

    # Event publishing configuration
    enable_events: bool = False
    task_metadata: dict[str, Any] | None = None

    # Message callback for tool results (run_task mode)
    message_callback: Callable[..., Awaitable[None]] | None = None

    # Status when the model ends the run without an explicit finish signal
    default_completion_status: str = "completed"

    # Optional billed-token ceiling for this loop invocation.
    token_budget: int | None = None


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
    last_response_hash: int | None = None
    repeat_count: int = 0

    # Empty tool-only iteration tracking
    process_wait_guard: ProcessWaitGuard = field(default_factory=ProcessWaitGuard)
    inspections: InspectionProgress = field(default_factory=InspectionProgress)
    advise_inspection: bool = False
    empty_tool_only_count: int = 0
    last_tool_only_signature: str | None = None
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
        response_signature = int(
            stable_payload_hash([response or "", tool_fingerprint])[:16], 16
        )
        if response_signature == self.last_response_hash:
            self.repeat_count += 1
            if self.repeat_count >= 2:
                return True
        else:
            self.repeat_count = 0
        self.last_response_hash = response_signature
        return False

    def check_trivial(self, response: str, threshold: int = 10) -> tuple[bool, bool]:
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
        iteration_results: list[dict[str, Any]],
        *,
        placeholder: str = "[Empty response from model]",
        repeat_threshold: int = 3,
        identity: ToolLoopIdentity | None = None,
    ) -> tuple[bool, str | None]:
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
        if allow_repeated_tool_use(identity):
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


@dataclass
class EngineSettings:
    """Immutable configuration for an Engine instance."""

    retry_attempts: int = 2
    backoff_seconds: float = 1.5
    streaming_default: bool = False
    token_budget_stop_enabled: bool = False
    wall_clock_stop_seconds: int | None = None
    eager_tool_calls: bool = False


class StopCondition:
    """Base class for pluggable stop conditions."""

    async def should_stop(self, engine: Engine) -> bool:
        raise NotImplementedError


# TODO: Look into how the mechanics of this work
# It would be redundant to stop something that happens to go over the budget
# when the context window manager is designed exactly to deal with this...
class TokenBudgetStop(StopCondition):
    async def should_stop(self, engine: Engine) -> bool:
        # Use the active agent's conversation window if available
        cm = engine.get_conversation_manager()
        cw = None
        if cm:
            if hasattr(cm, "get_current_context_window"):
                try:
                    cw = cm.get_current_context_window()
                except Exception:
                    cw = getattr(cm, "context_window", None)
            else:
                cw = getattr(cm, "context_window", None)
        return cw.is_over_budget() if cw else False


class WallClockStop(StopCondition):
    def __init__(self, max_seconds: int) -> None:
        self.max_delta = timedelta(seconds=max_seconds)

    async def should_stop(self, engine: Engine) -> bool:
        return datetime.utcnow() - engine.start_time >= self.max_delta


class ExternalCallbackStop(StopCondition):
    def __init__(self, coro: Callable[[Engine], Coroutine[Any, Any, bool]]) -> None:
        self.coro = coro

    async def should_stop(self, engine: Engine) -> bool:
        return await self.coro(engine)


@dataclass
class EngineAgent:
    """Registered agent runtime with its own conversation manager and optional
    component overrides.

    By default, agents inherit the Engine's shared `api_client`, `tool_manager`,
    and `action_executor` unless explicitly provided.
    """

    agent_id: str
    conversation_manager: ConversationManager
    settings: EngineSettings | None = None
    api_client: APIClient | None = None
    tool_manager: ToolManager | None = None
    action_executor: ActionExecutor | None = None


@dataclass
class EngineRunState:
    """Per-request run state for concurrent Engine usage."""

    current_agent_id: str | None = None
    current_iteration: int = 0
    start_time: datetime = field(default_factory=datetime.utcnow)
    loop_state: LoopState = field(default_factory=LoopState)
    scoped_conversation_managers: dict[tuple[int, str], Any] = field(
        default_factory=dict
    )
    api_client: Any | None = None
    model_config: Any | None = None
    provider_attempt_usage: dict[str, Any] = field(default_factory=dict)
    summary_usage: dict[str, Any] = field(default_factory=dict)
    summary_budget_limited: bool = False
    stream_scope: StreamScope | None = None
    provider_state: ProviderRunState = field(default_factory=ProviderRunState)
    context_epochs: dict[tuple[int, str], ContextEpoch] = field(default_factory=dict)
    request_prefixes: dict[tuple[int, str], RequestPrefix] = field(default_factory=dict)
    closed: bool = False


_CURRENT_ENGINE_RUN_STATE: ContextVar[EngineRunState | None] = ContextVar(
    "penguin_engine_run_state",
    default=None,
)
