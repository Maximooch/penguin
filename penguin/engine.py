"""Shared reasoning loop for conversational responses and task runs."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from penguin.config import TASK_COMPLETION_PHRASE
from penguin.constants import UI_ASYNC_SLEEP_SECONDS
from penguin.core_runtime.process_notifications import process_session_scope
from penguin.core_runtime.process_streaming import stream_callback_scope
from penguin.engine_runtime.agents import AgentEngineFacade
from penguin.engine_runtime.context import (
    ContextEngineFacade,
    _context_previews_enabled,
    _ScopedConversationManager,
    _trace_log_info,
)
from penguin.engine_runtime.guards import _TOOL_ONLY_STALL_NOTES, GuardEngineFacade
from penguin.engine_runtime.provider import ProviderEngineFacade, _accumulate_usage
from penguin.engine_runtime.state import (
    _CURRENT_ENGINE_RUN_STATE,
    EngineAgent,
    EngineRunState,
    EngineSettings,
    ExternalCallbackStop,
    LoopConfig,
    LoopState,
    ResourceSnapshot,
    StopCondition,
    TokenBudgetStop,
    WallClockStop,
)
from penguin.engine_runtime.tools import ToolEngineFacade
from penguin.llm.background_task import new_background_task
from penguin.llm.contracts import FinishReason, LLMProviderError
from penguin.llm.provider_events import is_identifier_only_reply
from penguin.llm.provider_transform import native_tool_format
from penguin.llm.provider_turn import ProviderTurn, prepare_turn_tools
from penguin.llm.runtime import EagerReadDispatcher, eager_tool_calls_enabled
from penguin.llm.tool_delivery import ToolDeliveries, delivery_problem
from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.executor import ensure_child_slot
from penguin.multi.mailbox import AgentMailbox
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_packet import prepare_context_packet
from penguin.system.conversation_manager import ConversationManager
from penguin.system.execution_context import get_current_execution_context
from penguin.system.request_prefix import RequestPrefix
from penguin.system.state import MessageCategory
from penguin.tools import ToolManager
from penguin.utils.errors import LLMEmptyResponseError
from penguin.utils.parser import ActionExecutor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from penguin.llm.api_client import APIClient

__all__ = [
    "MAX_CONSECUTIVE_OUTPUT_CONTINUATIONS",
    "MAX_MALFORMED_ACTION_REPAIRS",
    "Engine",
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


class Engine(
    AgentEngineFacade,
    ContextEngineFacade,
    GuardEngineFacade,
    ProviderEngineFacade,
    ToolEngineFacade,
):
    """High-level coordinator for reasoning / action loops."""

    def __init__(
        self,
        settings: EngineSettings,
        conversation_manager: ConversationManager,
        api_client: APIClient,
        tool_manager: ToolManager,
        action_executor: ActionExecutor,
        *,
        stop_conditions: Sequence[StopCondition] | None = None,
    ) -> None:
        self.settings = settings
        # Shared components (agents can override per-agent)
        self.api_client = api_client
        self.tool_manager = tool_manager
        self.action_executor = action_executor
        self.stop_conditions: list[StopCondition] = list(stop_conditions or [])

        # Multi-agent registry and defaults
        self.agents: dict[str, EngineAgent] = {}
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

        # Light run-time state
        self._pending_scoped_conversation_managers: dict[tuple[str, str], Any] = {}

    async def _iteration_loop(
        self,
        cm: ConversationManager,
        config: LoopConfig,
        max_iterations: int | None,
    ) -> dict[str, Any]:
        """Unified iteration loop for both run_response and run_task modes.

        This method consolidates the shared loop logic, using LoopConfig to handle
        the differences between modes.

        Args:
            cm: Conversation manager for the target agent
            config: Loop configuration specifying mode-specific behavior
            max_iterations: Optional explicit iteration limit. ``None`` runs until
                another completion, interruption, or failure condition occurs.

        Returns:
            A mapping with the reply, iterations, actions, status and elapsed time.
        """
        last_response = ""
        all_action_results = []
        cumulative_usage: dict[str, Any] = {}
        completion_status = config.default_completion_status
        limit_status = (
            "max_iterations" if config.mode == "response" else "iterations_exceeded"
        )
        finish_status: str | None = None
        finish_summary: str | None = None
        turn_error: dict[str, Any] | None = None

        from penguin.multi.executor import current_agent_task

        child = current_agent_task()
        token_budget = config.token_budget
        if child is not None and child.token_budget is not None:
            token_budget = (
                child.token_budget
                if token_budget is None
                else min(token_budget, child.token_budget)
            )

        def budget_spent() -> bool:
            return (
                token_budget is not None
                and int(cumulative_usage.get("total_tokens", 0) or 0) >= token_budget
            )

        # Reset loop state for this run
        self._get_loop_state().reset()
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        recovery = run_state.provider_state.recovery if run_state else None
        if run_state is not None:
            run_state.summary_budget_limited = (
                config.token_budget is not None or recovery is not None
            )
        if recovery is not None:
            cumulative_usage, all_action_results = recovery.restore_loop(
                self._get_loop_state()
            )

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
                if recovery is not None:
                    recovery.before_step(
                        self.current_iteration,
                        cumulative_usage,
                        all_action_results,
                        self._get_loop_state(),
                    )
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
                    f"response_len={len(last_response or '')}, "
                    f"actions={len(iteration_results)}"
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
                            "Task completion signal detected via "
                            f"'{config.termination_action}' (status: {finish_status})"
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
                            f"Response completion: {config.termination_action} tool "
                            "called"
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
                        "Response mentioned %s without a parsed action, chars=%s",
                        config.termination_action,
                        len(last_response),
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
                        "Completion phrase detected in %s loop output without "
                        "explicit action.",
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
                            "Assistant returned malformed tool syntax; requesting a "
                            "repair turn.",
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
                logger.warning("Failed to save conversation after cancellation")
            raise

        except (LLMEmptyResponseError, LLMProviderError) as exc:
            cumulative_usage = _accumulate_usage(
                cumulative_usage,
                self._consume_provider_attempt_usage(),
            )
            failure = await self._provider_failure(cm, exc)
            completion_status = failure["status"]
            turn_error = failure["error"]
            last_response = ""
            if config.message_callback:
                await config.message_callback(turn_error["message"], "error")

            if config.enable_events and config.task_metadata:
                await self._publish_task_event(
                    "FAILED",
                    config.task_metadata,
                    {
                        "error": turn_error["message"],
                        "recoverable": failure["recoverable"],
                        "diagnostic_id": turn_error["diagnostic_id"],
                        "iteration": self.current_iteration,
                        "max_iterations": max_iterations,
                    },
                )

        except Exception as error:
            cumulative_usage = _accumulate_usage(
                cumulative_usage,
                self._consume_provider_attempt_usage(),
            )
            # Exception text can include the request, tool output or credentials.
            # Correlate reports without copying that data to the UI or event bus.
            diagnostic_id = f"engine_{uuid.uuid4().hex[:12]}"
            logger.error(
                "Engine %s loop failed at iteration %s, type=%s diagnostic_id=%s",
                config.mode,
                self.current_iteration,
                type(error).__name__,
                diagnostic_id,
            )
            completion_status = "error"
            message = (
                f"Penguin could not finish this turn. Diagnostic ID {diagnostic_id}."
            )
            turn_error = {
                "category": "internal",
                "message": message,
                "retryable": False,
                "diagnostic_id": diagnostic_id,
            }
            if config.mode == "response":
                last_response = message
            if config.message_callback:
                await config.message_callback(message, "error")

            if config.enable_events and config.task_metadata:
                await self._publish_task_event(
                    "FAILED",
                    config.task_metadata,
                    {
                        "error": message,
                        "recoverable": False,
                        "diagnostic_id": diagnostic_id,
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
            "error": turn_error,
            "recoverable": (
                bool(turn_error.get("retryable")) if turn_error is not None else None
            ),
            "execution_time": (datetime.utcnow() - self.start_time).total_seconds(),
        }

    async def _publish_task_event(
        self,
        event_type: str,
        task_metadata: dict[str, Any],
        extra_data: dict[str, Any],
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
            except Exception:
                logger.warning("Failed to save conversation state")
        else:
            _save_and_flush()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run_single_turn(
        self,
        prompt: str,
        *,
        image_paths: list[str] | None = None,
        tools_enabled: bool = True,
        streaming: bool | None = None,
        stream_callback: Callable[[str], None] | None = None,
        agent_id: str | None = None,
        agent_role: str | None = None,
        api_client_override: Any | None = None,
        model_config_override: Any | None = None,
    ) -> dict[str, Any]:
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

    async def stream(
        self, prompt: str, *, agent_id: str | None = None
    ) -> AsyncIterator[str]:
        """Yield chunks as they arrive (if provider supports streaming)."""
        from contextlib import aclosing

        async with aclosing(self._llm_stream(prompt, agent_id=agent_id)) as stream:
            async for chunk in stream:
                yield chunk

    async def run_response(
        self,
        prompt: str,
        *,
        image_paths: list[str] | None = None,
        max_iterations: int | None = None,
        streaming: bool | None = None,
        stream_callback: Callable[[str], None] | None = None,
        agent_id: str | None = None,
        agent_role: str | None = None,
        api_client_override: Any | None = None,
        model_config_override: Any | None = None,
    ) -> dict[str, Any]:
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
                return aggregate_result(
                    await self._iteration_loop(cm, config, max_iters)
                )

    async def run_task(
        self,
        task_prompt: str,
        image_paths: list[str] | None = None,
        max_iterations: int | None = None,
        task_context: dict[str, Any] | None = None,
        task_id: str | None = None,
        task_name: str | None = None,
        completion_phrases: list[str] | None = None,
        on_completion: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        enable_events: bool = True,
        message_callback: Callable[[str, str], Awaitable[None]] | None = None,
        agent_id: str | None = None,
        agent_role: str | None = None,
        api_client_override: Any | None = None,
        model_config_override: Any | None = None,
        token_budget: int | None = None,
    ) -> dict[str, Any]:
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
                    logger.error("Error in completion callback")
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

        with (
            self._run_state_scope(
                selected, api_client_override, model_config_override
            ) as run,
            ExitStack() as lifetime,
        ):
            self.current_iteration = 0
            self.start_time = task_start_time
            cm, _api, _tm, _ae = self._resolve_components(self.current_agent_id)
            all_completion_phrases = [TASK_COMPLETION_PHRASE]
            if completion_phrases:
                all_completion_phrases.extend(completion_phrases)
            recovery = lifetime.enter_context(
                new_background_task(
                    cm,
                    _api,
                    agent_id=selected,
                    settings=self.settings,
                    metadata=task_metadata,
                    phrases=all_completion_phrases,
                    token_budget=token_budget,
                )
            )
            run.provider_state.recovery = recovery
            internal_prompt = bool(
                task_context and task_context.get("internal_prompt") is True
            )
            prepare_kwargs: dict[str, Any] = {"image_paths": image_paths}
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
            if recovery is not None:
                recovery.state.prompt_id = recovery.checked_session().messages[-1].id

            telemetry = getattr(self, "telemetry", None)
            if telemetry is not None:
                await telemetry.record_task(self.current_agent_id, task_name)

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
                action_name: str | None = None,
            ) -> None:
                if message_callback:
                    await message_callback(chunk, message_type)

            async def task_stream_adapter(
                chunk: str,
                message_type: str = "assistant",
                action_name: str | None = None,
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
                result = aggregate_result(
                    await self._iteration_loop(cm, config, max_iters)
                )
            result["task"] = task_metadata
            if recovery is not None:
                recovery.finish(result)

            if on_completion:
                try:
                    await on_completion(result)
                except Exception:
                    logger.error("Error in completion callback")
                    raise

            return result

    async def resume_background_task(
        self,
        task_id: str,
        *,
        session_id: str,
        agent_id: str | None = None,
        response_id: str | None = None,
        task_context: dict[str, Any] | None = None,
        resolutions: dict[str, dict[str, Any]] | None = None,
        api_client_override: Any = None,
    ) -> dict[str, Any]:
        """Resume a claimed task on its original session after process loss.

        Uncertain submissions or effects return ``reconciliation_required``.
        Supply only independently verified response IDs or terminal outcomes.
        A previously admitted tool batch is never dispatched a second time.
        """
        from penguin.llm.background_resume import resume_background_task

        return await resume_background_task(
            self,
            task_id=task_id,
            session_id=session_id,
            agent_id=agent_id,
            response_id=response_id,
            task_context=task_context,
            resolutions=resolutions,
            api_client=api_client_override,
        )

    # ------------------------------------------------------------------
    # Child-engine spawning (stub - process mode)
    # ------------------------------------------------------------------

    async def spawn_child(
        self,
        *,
        purpose: str = "child",
        inherit_tools: bool = False,
        shared_conversation: bool = False,
    ) -> Engine:
        """Spawn a sub-engine in a separate process.  Minimal stub for now."""
        logger.warning("spawn_child is a stub - running in-process for now")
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

    def _apply_agent_mode_notice(
        self,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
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
        streaming: bool | None = None,
        stream_callback: Callable[[str], None] | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a single LLM step: call model, handle tool calls, execute actions.

        This is a slim orchestrator that delegates to helper methods:
        - prepare_turn_tools(): Prepare provider-native tools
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
            self._conversation_session_id(cm) or "",
            "model_step",
        )
        # Resolve schemas first so the model's fixed input costs are reserved
        # before deciding how much history fits.
        llm_step_started = time.perf_counter()
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if streaming and run_state is not None and run_state.stream_scope is None:
            run_state.stream_scope = stream_callback_scope(
                stream_callback
            ) or self._response_stream_scope(cm, agent_id)
        model_config = (
            (run_state.model_config if run_state is not None else None)
            or getattr(api_client, "model_config", None)
            or self._get_runtime_model_config()
        )
        # A schema failure must never silently enable ActionXML execution.
        codeact_enabled = tools_enabled and native_tool_format(model_config) is None
        extra_kwargs = (
            prepare_turn_tools(model_config, tool_manager) if tools_enabled else {}
        )
        epoch = None
        turn = ProviderTurn()
        if run_state is not None:
            session = self._conversation_session(cm)
            key = (id(cm.conversation), getattr(session, "id", None) or "")
            epoch = run_state.context_epochs.setdefault(key, ContextEpoch())
            turn = run_state.provider_state.prepare_turn(
                model_config=model_config,
                api_client=api_client,
                manager=cm,
                session=session,
                engine_id=id(self),
                agent_id=agent_id or self.current_agent_id or self.default_agent_id,
            )
        packet = await prepare_context_packet(
            cm.conversation,
            api_client=api_client,
            model_config=model_config,
            tool_kwargs=extra_kwargs,
            apply_notice=self._apply_agent_mode_notice,
            epoch=epoch,
            budget_limited=bool(run_state and run_state.summary_budget_limited),
            replay=turn.replay,
            artifact_dir=self._tool_output_artifact_dir(cm),
            core=getattr(cm, "core", None),
            agent_id=agent_id or self.current_agent_id or self.default_agent_id,
        )
        messages = packet.messages
        if packet.summary_usage:
            usage_state = run_state or self._default_run_state
            usage_state.summary_usage = _accumulate_usage(
                usage_state.summary_usage, packet.summary_usage
            )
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
            "engine.llm_step.start request=%s session=%s agent=%s cm=%s conv=%s "
            "conv_session=%s msgs=%s last_role=%s last_preview=%r streaming=%s "
            "tools=%s",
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
            eager_dispatcher: EagerReadDispatcher | None = None
            eager_accumulator = None
            if (
                tools_enabled
                and streaming
                and eager_tool_calls_enabled(getattr(self, "settings", None))
            ):
                handler_for_eager = getattr(api_client, "client_handler", None)
                acc = getattr(handler_for_eager, "_tool_calls", None)
                if acc is not None and callable(
                    getattr(acc, "set_on_call_ready", None)
                ):
                    eager_dispatcher = EagerReadDispatcher(
                        tool_manager=tool_manager,
                        policy=self._tool_execution_policy(cm, catch_exceptions=True),
                        deliveries=ToolDeliveries.for_conversation(cm.conversation),
                    )
                    acc.set_on_call_ready(eager_dispatcher.on_call_ready)
                    eager_accumulator = acc

            try:
                with turn.activate(), packet.activate(api_client):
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
                    turn.accept()
            except BaseException:
                if eager_dispatcher is not None:
                    eager_dispatcher.cancel_all()
                raise
            finally:
                if eager_accumulator is not None:
                    eager_accumulator.set_on_call_ready(None)
            handler = getattr(api_client, "client_handler", None)
            finish_reason_getter = getattr(handler, "get_last_finish_reason", None)
            finish_reason = None
            if callable(finish_reason_getter):
                try:
                    finish_reason = finish_reason_getter()
                except Exception:
                    logger.debug("Failed to read provider finish reason")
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
        if not turn.already_finalized:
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
                    logger.debug("Live step usage update skipped")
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
            logger.debug("Elastic governor step tick skipped")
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
        responses_action_results = await turn.recovered_results(cm, api_client)
        if responses_action_results is None and tools_enabled:
            responses_action_results = await self._handle_responses_tool_calls(
                api_client,
                tool_manager,
                cm,
                eager_dispatcher=eager_dispatcher,
            )
        responses_action_results = responses_action_results or []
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

        usage = self._consume_provider_attempt_usage(api_client)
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
            self._conversation_session_id(cm) or "",
            "step_completed",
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

    # ------------------------------------------------------------------
    # Convenience: explicit per-agent single-turn helper
    # ------------------------------------------------------------------
    async def run_agent_turn(
        self,
        agent_id: str,
        prompt: str,
        *,
        image_path: str | None = None,
        tools_enabled: bool = True,
        streaming: bool | None = None,
        stream_callback: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run a single prompt with the registered agent and optional image."""
        return await self.run_single_turn(
            prompt,
            image_paths=[image_path] if image_path else None,
            tools_enabled=tools_enabled,
            streaming=streaming,
            stream_callback=stream_callback,
            agent_id=agent_id,
        )
