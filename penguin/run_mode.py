"""
RunMode provides autonomous operation capabilities for the Penguin AI assistant.
It allows the AI to switch from interactive conversation to autonomous task execution
while maintaining the existing conversation context and tool capabilities.
"""

import asyncio
import logging
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Callable, Awaitable, Union

from penguin.config import (
    CONTINUOUS_COMPLETION_PHRASE,
    EMERGENCY_STOP_PHRASE,
    TASK_COMPLETION_PHRASE,
    NEED_USER_CLARIFICATION_PHRASE,
)
from penguin.project.claims import FirstTask, scheduled_task
from penguin.project.exceptions import StateTransitionError
from penguin.project.turns import ProjectTurnError, project_turn
from penguin.runtime.clarification_view import shared_status, turn_metadata
from penguin.runtime.clarifications import record_question
from penguin.runtime.evidence import observed_changes
from penguin.runtime.execution import RunStopped, execute_attempt, execute_claim, ready_for_review
from penguin.runtime.runmode_outcome import RunModeOutcome
from penguin.runtime.time_limits import (
    InvocationExpired,
    InvocationLimit,
    invocation,
    remaining_seconds,
    validate_minutes,
)
from penguin.system.state import MessageCategory

logger = logging.getLogger(__name__)

# Custom type for event callback
EventCallback = Callable[[Dict[str, Any]], Awaitable[None]]


@dataclass
class TaskSchedule:
    """Represents a scheduled task with timing and priority information"""

    name: str
    description: str
    schedule_type: str  # 'once', 'interval'
    interval: Optional[timedelta] = None
    next_run: Optional[datetime] = None
    priority: int = 1
    context: Dict[str, Any] = None
    max_duration: Optional[timedelta] = None


class RunMode:
    """
    Manages autonomous operation mode for PenguinCore sessions.

    RunMode orchestrates task execution in autonomous mode,
    delegating actual LLM interaction and execution to the Engine.
    It handles:

    1. Task selection and sequencing
    2. Continuous mode operation
    3. Time limits and health checks
    4. Event emission for UI updates

    It relies on Engine for all LLM interaction, action parsing, and execution.
    """

    # Consecutive empty LLM responses tolerated before continuous mode ends.
    MAX_CONSECUTIVE_EMPTY_RESPONSES = 5
    # Consecutive failed tasks tolerated before continuous mode ends.
    MAX_CONSECUTIVE_TASK_ERRORS = 5
    # Engine statuses that the next task cannot improve on: the user stopped
    # the run, the budget is spent, or the provider refused for good.
    TERMINAL_TASK_STATUSES = frozenset({
        "stopped", "budget_limited", "provider_error", "interrupted",
        "cancelled", "timed_out", "failed",
    })
    WAITING_STATUSES = frozenset({"waiting_input", "needs_input", "clarification_needed"})
    # Engine statuses that may be transient; retried, up to the limit above.
    RETRYABLE_TASK_ERROR_STATUSES = frozenset({"error", "provider_recoverable_error"})

    def __init__(
        self,
        core,
        max_iterations: Optional[int] = None,
        time_limit: Optional[int] = None,
        event_callback: Optional[EventCallback] = None,
        api_client_override: Optional[Any] = None,
        model_config_override: Optional[Any] = None,
    ):
        """
        Initialize RunMode.

        Args:
            core: PenguinCore instance to use
            max_iterations: Optional explicit iteration limit per task. ``None``
                means no Penguin-local iteration limit.
            time_limit: Optional invocation time limit in positive whole minutes
            event_callback: Optional callback for emitting events to UI
            api_client_override: Optional request-scoped API client.
            model_config_override: Optional request-scoped model configuration.
        """
        self.core = core
        self.max_iterations = max_iterations
        self._interrupted = False
        self.continuous_mode = False
        self.current_task_name = None
        self.event_callback = event_callback
        self.api_client_override = api_client_override
        self.model_config_override = model_config_override
        self.event_bus: Optional[Any] = None
        self._event_handler_subscriptions: List[tuple[str, Callable[..., Any]]] = []

        # Initialize timing variables
        self.start_time = datetime.now()
        self.last_health_check = datetime.now()
        self.health_check_interval = timedelta(seconds=30)
        validate_minutes(time_limit)
        self.time_limit = timedelta(minutes=time_limit) if time_limit else None

        # Task completion settings from config
        self.TASK_COMPLETION_PHRASE = TASK_COMPLETION_PHRASE
        self.CONTINUOUS_COMPLETION_PHRASE = CONTINUOUS_COMPLETION_PHRASE
        self.EMERGENCY_STOP_PHRASE = EMERGENCY_STOP_PHRASE
        self.NEED_USER_CLARIFICATION_PHRASE = NEED_USER_CLARIFICATION_PHRASE
        self._shutdown_requested = False

    @staticmethod
    def _is_session_goal_context(context: Optional[Dict[str, Any]]) -> bool:
        """Return whether dedicated session-goal lifecycle events own this run."""
        return bool(context and context.get("run_kind") == "session_goal")

    async def _emit_provider_error_message(self, result: Dict[str, Any]) -> bool:
        """Project a typed provider failure into the OpenCode transcript."""
        if result.get("status") not in {
            "provider_recoverable_error",
            "provider_error",
        }:
            return False

        error = result.get("error")
        if not isinstance(error, dict):
            return False
        message = error.get("message")
        if not isinstance(message, str) or not message.strip():
            message = "Provider request failed"

        emit_error = getattr(self.core, "_emit_opencode_assistant_error", None)
        if not callable(emit_error):
            return False
        try:
            await emit_error(message, error=error)
        except Exception:
            logger.warning("Failed to emit provider error to OpenCode", exc_info=True)
            return False
        return True

    def _setup_event_handlers(self) -> None:
        """Set up event handlers for task events if EventBus is available."""
        if self._event_handler_subscriptions:
            return

        try:
            from penguin.utils.events import EventBus, EventPriority, TaskEvent

            self.event_bus = EventBus.get_instance()
            handlers = (
                (
                    TaskEvent.STARTED.value,
                    self._on_task_started,
                    EventPriority.NORMAL,
                ),
                (
                    TaskEvent.PROGRESSED.value,
                    self._on_task_progress,
                    EventPriority.NORMAL,
                ),
                (
                    TaskEvent.COMPLETED.value,
                    self._on_task_completed,
                    EventPriority.NORMAL,
                ),
                (
                    TaskEvent.NEEDS_INPUT.value,
                    self._on_task_needs_input,
                    EventPriority.HIGH,
                ),
            )
            for event_type, handler, priority in handlers:
                self.event_bus.subscribe(event_type, handler, priority)
                self._event_handler_subscriptions.append((event_type, handler))
        except (ImportError, AttributeError):
            self._teardown_event_handlers()
            # EventBus not available yet, continue with normal operation
            logger.debug(
                "EventBus not available for RunMode; using direct event callback"
            )

    def _teardown_event_handlers(self) -> None:
        """Remove this RunMode instance's EventBus subscriptions."""
        event_bus = self.event_bus
        if event_bus is not None:
            for event_type, handler in self._event_handler_subscriptions:
                try:
                    event_bus.unsubscribe(event_type, handler)
                except Exception:
                    logger.debug(
                        "Failed to unsubscribe RunMode handler for %s",
                        event_type,
                        exc_info=True,
                    )
        self._event_handler_subscriptions.clear()
        self.event_bus = None

    async def _on_task_started(self, data):
        """Handle task started event."""
        task_prompt = data.get("task_prompt", "Unknown task")
        max_iterations = data.get("max_iterations", self.max_iterations)
        logger.info(
            f"Event: Task started - {task_prompt} (max {max_iterations} iterations)"
        )
        await self._emit_event(
            {
                "type": "status",
                "status_type": "task_started",
                "data": {
                    "task_prompt": task_prompt,
                    "max_iterations": max_iterations,
                    **data,  # include original data
                },
            }
        )

    async def _on_task_progress(self, data):
        """Handle task progress event."""
        iteration = data.get("iteration", 0)
        max_iterations = data.get("max_iterations", self.max_iterations)
        progress = data.get("progress", 0)
        logger.info(
            f"Event: Task progress - Iteration {iteration}/{max_iterations} - Progress: {progress}%"
        )
        await self._emit_event(
            {
                "type": "status",
                "status_type": "task_progress",
                "data": {
                    "iteration": iteration,
                    "max_iterations": max_iterations,
                    "progress": progress,
                    **data,
                },
            }
        )

    async def _on_task_completed(self, data):
        """Handle task completed event."""
        iteration = data.get("iteration", 0)
        logger.info(f"Event: Task completed after {iteration} iterations")
        await self._emit_event(
            {
                "type": "status",
                "status_type": "task_completed_eventbus",
                "data": {"iteration": iteration, **data},
            }
        )

    async def _on_task_needs_input(self, data):
        """Handle task needs input event."""
        logger.info("Task needs user input")
        await self._emit_event(
            {
                "type": "status",
                "status_type": "clarification_needed_eventbus",
                "data": shared_status("clarification_needed_eventbus", data),
            }
        )

    async def _emit_event(self, event_data: Dict[str, Any]) -> None:
        """
        Emit event using Core's event system or callback.

        Uses both the Core's event system when available and the
        callback provided during initialization.

        Args:
            event_data: Dictionary containing event information
        """
        try:
            # First try using Core's event system
            if hasattr(self.core, "emit_ui_event"):
                event_type = event_data.get("type", "status")

                # Convert our event format to Core's format
                if event_type == "message":
                    if event_data.get("role") == "assistant":
                        # Assistant text is already streamed – skip to avoid duplicates
                        return
                    await self.core.emit_ui_event(
                        "message",
                        {
                            "role": event_data.get("role", "system"),
                            "content": event_data.get("content", ""),
                            "category": event_data.get(
                                "category", MessageCategory.SYSTEM
                            ),
                            "metadata": event_data.get("metadata", {}),
                        },
                    )
                elif event_type == "status":
                    # For status events
                    await self.core.emit_ui_event(
                        "status",
                        {
                            "status_type": event_data.get("status_type", "unknown"),
                            "data": event_data.get("data", {}),
                        },
                    )
                elif event_type == "error":
                    # For error events
                    await self.core.emit_ui_event(
                        "error",
                        {
                            "message": event_data.get("message", "Unknown error"),
                            "source": event_data.get("source", "runmode"),
                            "details": event_data.get("details", {}),
                        },
                    )
                else:
                    # For any other events
                    await self.core.emit_ui_event(event_type, event_data)

            # Also use callback if provided AND it's not the same handler already reached
            if self.event_callback and (
                not hasattr(self.core, "emit_ui_event")
                or self.event_callback is not getattr(self.core, "_handle_run_mode_event", None)
            ):
                await self.event_callback(event_data)

        except Exception as e:
            logger.error(f"Error in RunMode._emit_event: {e}", exc_info=True)

    async def start(
        self,
        name: str,
        description: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        *,
        first_task: FirstTask | None = None,
    ) -> Dict[str, Any]:
        """
        Start autonomous execution mode with specified task details.

        Args:
            name: Name of the task
            description: Optional description (will be fetched from task if not provided)
            context: Optional additional context or parameters for the task

        Returns:
            Dictionary with task execution results
        """
        project_id = (context or {}).get("project_id")
        try:
            async with invocation(
                getattr(self.core, "project_manager", None), project_id, self.time_limit
            ) as limit:
                return await self._start_one(name, description, context, limit, first_task)
        except InvocationExpired as exc:
            outcome = RunModeOutcome(
                project_id, reason=str(exc), task_id=(context or {}).get("task_id")
            )
            await self._report_time_limit(outcome)
            return outcome.view()

    async def _report_time_limit(self, outcome: RunModeOutcome) -> None:
        await self._emit_event(
            {
                "type": "status",
                "status_type": "time_limit_reached",
                "data": {
                    "summary": outcome.view()["message"],
                    "reason": outcome.reason,
                    "task_id": outcome.task_id,
                    "project_id": outcome.project_id,
                },
            }
        )

    async def _start_one(
        self,
        name: str,
        description: str | None,
        context: dict[str, Any] | None,
        limit: InvocationLimit,
        first_task: FirstTask | None,
    ) -> dict[str, Any]:
        self.current_task_name = name
        try:
            if not self._is_session_goal_context(context):
                self._setup_event_handlers()

            # Get task from project manager
            task = None
            project_manager = self.core.project_manager
            task_id = context.get("task_id") if context else None
            project_id = context.get("project_id") if context else None

            if task_id:
                task = await project_manager.get_task_async(task_id)
                if task and project_id and getattr(task, "project_id", None) != project_id:
                    return {
                        "status": "error",
                        "message": "Task does not belong to the selected project",
                        "completion_type": "error",
                    }
                if not task:
                    error_msg = (
                        f"Task ID '{task_id}' could not be resolved. "
                        "Refusing ambiguous title fallback."
                    )
                    await self._emit_event(
                        {
                            "type": "error",
                            "source": "runmode_task_setup",
                            "message": error_msg,
                        }
                    )
                    return {
                        "status": "error",
                        "message": error_msg,
                        "completion_type": "error",
                    }

            elif not description:
                candidate_tasks = await project_manager.list_tasks_async(
                    project_id=project_id
                )
                matching_tasks = [
                    t for t in candidate_tasks if t.title.lower() == name.lower()
                ]

                if len(matching_tasks) == 1:
                    task = matching_tasks[0]
                elif len(matching_tasks) > 1:
                    scope = f"project '{project_id}'" if project_id else "global scope"
                    error_msg = (
                        f"Task title '{name}' is ambiguous in {scope}. "
                        "Provide task_id explicitly."
                    )
                    await self._emit_event(
                        {
                            "type": "error",
                            "source": "runmode_task_setup",
                            "message": error_msg,
                        }
                    )
                    return {
                        "status": "error",
                        "message": error_msg,
                        "completion_type": "error",
                    }

            if first_task and not first_task.matches(task):
                return RunModeOutcome(
                    project_id, reason="task_unavailable", task_id=first_task.task_id
                ).view()

            # If task still not found and no description given, it's an error
            if not task and not description:
                scope = f"project '{project_id}'" if project_id else "available tasks"
                error_msg = (
                    f"Task '{name}' could not be resolved in {scope} and no fallback "
                    "description was provided."
                )
                await self._emit_event(
                    {
                        "type": "error",
                        "source": "runmode_task_setup",
                        "message": error_msg,
                    }
                )
                return {
                    "status": "error",
                    "message": error_msg,
                    "completion_type": "error",
                }

            # Use task description if found and none was provided
            if task and not project_id:
                await limit.include_project(project_manager, getattr(task, "project_id", None))
            if task and not description:
                description = task.description

            # Emit task started event
            logger.info(f"RunMode: Starting single task mode for: {name}")
            await self._emit_event(
                {
                    "type": "message",
                    "role": "system",
                    "content": f"Starting task: {name}",
                    "category": MessageCategory.SYSTEM,
                }
            )
            await self._emit_event(
                {
                    "type": "status",
                    "status_type": "task_started",
                    "data": {"task_name": name, "description": description},
                }
            )

            # Execute the task
            task_context = dict(context or {})
            if task:
                task_context["task_id"] = task.id
                task_context["project_id"] = getattr(task, "project_id", project_id)
            task_result = await execute_attempt(
                project_manager,
                task,
                lambda: self._execute_task(name, description, task_context),
            )

            # A one-shot attempt reports its result. Only the project workflow
            # can submit evidence and move a task into review.
            if self._ready_for_review(task_result):
                await self._emit_event(
                    {
                        "type": "status",
                        "status_type": "execution_pending_review",
                        "data": {
                            "task_name": name,
                            "task_id": task.id if task else None,
                            "run_id": task_result.get("run_id"),
                        },
                    }
                )

            if isinstance(task_result, dict):
                task_result.setdefault("task_name", name)
                if task:
                    task_result.setdefault("task_id", task.id)
                    task_result.setdefault(
                        "project_id", getattr(task, "project_id", project_id)
                    )
            return task_result

        except KeyboardInterrupt:
            self._interrupted = True
            logger.info("RunMode: Interrupted by user.")
            await self._emit_event(
                {
                    "type": "status",
                    "status_type": "run_interrupted",
                    "data": {"reason": "user_keyboard_interrupt"},
                }
            )
            return {
                "status": "interrupted",
                "message": "Task interrupted by user",
                "completion_type": "interrupted",
            }
        except Exception as e:
            error_msg = f"Error in run mode: {str(e)}"
            logger.error(error_msg)
            await self._emit_event(
                {
                    "type": "error",
                    "source": "runmode_start",
                    "message": str(e),
                    "details": {"traceback": traceback.format_exc()},
                }
            )
            return {"status": "error", "message": error_msg, "completion_type": "error"}
        finally:
            await self._cleanup()

    async def _cleanup(self) -> None:
        """Clean up run mode state."""
        self._teardown_event_handlers()
        self._interrupted = False
        self.current_task_name = None

    async def _persist_clarification_request(
        self,
        context: Optional[Dict[str, Any]],
        prompt: str,
    ) -> Optional[Dict[str, Any]]:
        """Persist a clarification request to task metadata when possible."""
        if not context:
            return None

        project_manager = getattr(self.core, "project_manager", None)
        if not project_manager:
            return None

        task_id = context.get("task_id") or context.get("id")
        if not task_id or task_id == "user_specified":
            return None

        return await asyncio.to_thread(
            record_question,
            project_manager.storage,
            task_id,
            prompt,
            remaining_seconds=remaining_seconds(),
        )

    async def resume_with_clarification(
        self,
        task_id: str,
        answer: str,
        answered_by: Optional[str] = None,
        *,
        question_id: str | None = None,
    ) -> Dict[str, Any]:
        """Resume a task by answering its latest open clarification request."""
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 16_384:
            return {
                "status": "error",
                "message": "Expected a nonempty answer up to 16,384 characters",
                "completion_type": "error",
            }
        project_manager = getattr(self.core, "project_manager", None)
        if not project_manager:
            return {
                "status": "error",
                "message": "Project manager not available",
                "completion_type": "error",
            }

        task = await project_manager.get_task_async(task_id)
        if not task:
            return {
                "status": "error",
                "message": f"Task '{task_id}' not found",
                "completion_type": "error",
            }

        metadata = dict(task.metadata or {})
        history = metadata.get("clarification_requests", [])
        if (
            not isinstance(history, list)
            or any(not isinstance(item, dict) for item in history)
            or sum(item.get("status") == "open" for item in history) > 1
        ):
            return {
                "status": "error",
                "message": "Invalid clarification history",
                "completion_type": "error",
            }
        clarification_requests = list(history)
        open_index = None
        for idx in range(len(clarification_requests) - 1, -1, -1):
            if clarification_requests[idx].get("status") == "open":
                open_index = idx
                break

        if open_index is None:
            return {
                "status": "error",
                "message": f"No open clarification request for task '{task_id}'",
                "completion_type": "error",
            }

        clarification = dict(clarification_requests[open_index])
        if question_id is not None and question_id != clarification.get("question_id"):
            return {
                "status": "error",
                "message": "The selected clarification is no longer open",
                "completion_type": "error",
            }
        clarification["answer"] = answer
        clarification["answered_by"] = answered_by
        clarification["answered_at"] = datetime.utcnow().isoformat()
        clarification["status"] = "answered"
        clarification_requests[open_index] = clarification
        metadata["clarification_requests"] = clarification_requests

        version = task.updated_at
        task.metadata = metadata
        task.updated_at = datetime.utcnow().isoformat()
        resumed_context = {
            "task_id": task.id,
            "project_id": getattr(task, "project_id", None),
            "internal_prompt": True,
            "clarification_answer": answer,
            "clarification_prompt": clarification.get("prompt"),
            "clarification_answered_by": answered_by,
        }

        async def resume_task() -> Dict[str, Any]:
            resumed_context.update(
                phase=task.phase, phase_value=task.phase.value,
                status=task.status.value, metadata=turn_metadata(task.metadata),
            )
            await self._emit_event(
                {
                    "type": "status",
                    "status_type": "clarification_answered",
                    "data": {
                        "task_id": task.id,
                        "question_id": clarification.get("question_id"),
                        "run_id": clarification.get("run_id"),
                    },
                }
            )
            return await self._execute_task(task.title, task.description, resumed_context)

        try:
            result = await execute_attempt(
                project_manager,
                task,
                resume_task,
                resume=clarification.get("run_id"),
                answer_version=version,
            )
        finally:
            logger.debug("Cleaning up run mode state")

            # If not in continuous mode, emit end event.
            if not self.continuous_mode:
                logger.info("RunMode: Session ended.")
                await self._emit_event(
                    {"type": "status", "status_type": "run_mode_ended", "data": {}}
                )
        return result

    async def start_continuous(
        self,
        specified_task_name: Optional[str] = None,
        task_description: Optional[str] = None,
        project_id: Optional[str] = None,
        use_dag: bool = True,
        *,
        single_selection: bool = False,
        first_task: FirstTask | None = None,
    ) -> dict[str, Any]:
        """
        Start continuous operation mode.

        Args:
            specified_task_name: Optional name of a specific task to prioritize
            task_description: Optional description/message if no specific task
            project_id: Optional project ID to scope task selection (enables DAG scheduling)
            use_dag: If True and project_id is set, use DAG-based task selection
            single_selection: Stop after one project claim without scheduling another
            first_task: A stored, pre-authorized selection to claim before the DAG
        """
        if single_selection and not project_id:
            raise ValueError("Single project selection requires a project ID")
        if first_task:
            if not first_task.task_id or (
                project_id is not None and project_id != first_task.project_id
            ):
                raise ValueError("Invalid initial task selection")
            project_id = first_task.project_id
            single_selection = single_selection or not project_id
        outcome = RunModeOutcome(project_id)
        try:
            async with invocation(
                getattr(self.core, "project_manager", None), project_id, self.time_limit
            ) as limit:
                await self._select_tasks(
                    specified_task_name, task_description, project_id, use_dag,
                    single_selection, outcome, limit, first_task,
                )
        except InvocationExpired as exc:
            outcome.reason = str(exc)
            await self._report_time_limit(outcome)
        finally:
            logger.debug("RunMode: Entering graceful shutdown for continuous mode.")
            await self._graceful_shutdown(outcome.view())
        return outcome.view()

    async def _select_tasks(
        self,
        specified_task_name: str | None,
        task_description: str | None,
        project_id: str | None,
        use_dag: bool,
        single_selection: bool,
        outcome: RunModeOutcome,
        limit: InvocationLimit,
        first_task: FirstTask | None,
    ) -> None:
        try:
            self._setup_event_handlers()
            self.continuous_mode = True
            self._active_project_id = project_id
            logger.debug("RunMode: Starting continuous operation mode")

            initial_continuous_mode_message = (
                "Starting continuous operation mode\n"
                + (f"Project: {project_id}\n" if project_id else "")
                + (f"Task: {specified_task_name}\n" if specified_task_name else "")
                + (f"Description: {task_description}\n" if task_description else "")
                + (
                    f"DAG scheduling: {'enabled' if use_dag and project_id else 'disabled'}\n"
                )
                + (
                    f"Time remaining: {limit.remaining() / 60:.1f} minutes\n"
                    if limit.end is not None
                    else ""
                )
                + "Press Ctrl+C to initiate graceful shutdown"
            )

            await self._emit_event(
                {
                    "type": "message",
                    "role": "system",
                    "content": initial_continuous_mode_message,
                    "category": MessageCategory.SYSTEM,
                }
            )

            self._shutdown_requested = False
            self.start_time = datetime.now()

            # If user specified a task name but no specific description, try to find its description
            if not first_task and specified_task_name and not task_description:
                try:
                    task = await asyncio.to_thread(
                        self.core.project_manager.get_task_by_title,
                        specified_task_name, project_id,
                    )
                    if task:
                        task_description = task.description
                        # Also capture project_id from task if not specified
                        if not project_id and task.project_id:
                            project_id = task.project_id
                            self._active_project_id = project_id
                            outcome.project_id = project_id
                except Exception as e:
                    logger.debug(f"Could not find task '{specified_task_name}': {e}")

            if not first_task and project_id and specified_task_name:
                await limit.include_project(self.core.project_manager, project_id)

            # If user specified a description but no task name, create a temporary task
            if task_description and not specified_task_name:
                specified_task_name = "user_specified_task"

            # Main continuous mode loop
            consecutive_empty_responses = 0
            consecutive_task_errors = 0
            while not self._shutdown_requested:
                logger.debug(
                    f"RunMode: Continuous mode loop - shutdown_requested: {self._shutdown_requested}"
                )

                if limit.remaining() <= 0:
                    outcome.reason = limit.source
                    await self._report_time_limit(outcome)
                    break

                # Check for interrupts using Core's state
                if getattr(self.core, "_interrupted", False):
                    logger.debug("Interrupt detected, waiting...")
                    await asyncio.sleep(0.1)
                    continue

                if first_task:
                    item = await self.core.project_manager.get_task_async(first_task.task_id)
                    if not first_task.matches(item):
                        outcome.reason = "task_unavailable"
                        outcome.task_id = first_task.task_id
                        break
                    task_data = self._task_to_data(item)
                else:
                    task_data = await self._get_next_task_data(
                        specified_task_name,
                        task_description,
                        project_id=project_id,
                        use_dag=use_dag,
                    )
                if not task_data:
                    if project_id:
                        logger.debug(
                            "No project-scoped tasks available; refusing synthetic drift task"
                        )
                        blocked_candidates = []
                        try:
                            blocked_candidates = await self.core.project_manager.get_blocked_ready_candidates_async(
                                project_id
                            )
                        except Exception as blocked_err:
                            logger.debug(
                                "Could not compute blocked project candidates for %s: %s",
                                project_id,
                                blocked_err,
                            )

                        idle_reason = (
                            "project_tasks_blocked"
                            if blocked_candidates
                            else "no_project_tasks_available"
                        )
                        outcome.reason = idle_reason
                        await self._emit_event(
                            {
                                "type": "status",
                                "status_type": "continuous_mode_idle",
                                "data": {
                                    "reason": idle_reason,
                                    "project_id": project_id,
                                    "blocked_tasks": blocked_candidates,
                                },
                            }
                        )
                        if blocked_candidates:
                            await self._emit_event(
                                {
                                    "type": "message",
                                    "role": "system",
                                    "content": (
                                        "Project execution paused: remaining active tasks are "
                                        "blocked by dependency policy. Approve review-ready "
                                        "upstream tasks or use review_ready_ok/artifact_ready "
                                        "dependency specs where parallel progress is intended."
                                    ),
                                    "category": MessageCategory.SYSTEM,
                                }
                            )
                        self._shutdown_requested = True
                        break

                    logger.debug("No tasks available, determining next step")
                    # Create general task to determine next steps
                    task_data = {
                        "name": "determine_next_step",
                        "description": "Based on the current project state, determine the next logical step to take.",
                        "context": {},
                    }

                task_id = (task_data.get("context") or {}).get("id")
                project_manager = getattr(self.core, "project_manager", None)
                async with scheduled_task(
                    project_manager, task_id,
                    expected_updated_at=first_task.updated_at if first_task else None,
                ) as claim:
                    if not claim.acquired:
                        # A stale selection must never enter the Engine. Re-select
                        # the frontier without racing the successful claimant.
                        if first_task or specified_task_name or single_selection:
                            outcome.reason = "task_unavailable"
                            self._shutdown_requested = True
                            break
                        await asyncio.sleep(0.1)
                        continue
                    # The first claim advances the version. From now on select
                    # only the current project's ready DAG, never the global title.
                    if first_task:
                        first_task = specified_task_name = task_description = None
                    outcome.task_id = task_id
                    task_result = await execute_claim(
                        project_manager,
                        task_id,
                        claim.owner,
                        lambda: self._execute_task(
                            task_data["name"], task_data["description"], task_data["context"]
                        ),
                    )
                    project_task = bool(
                        (project_id or claim.owner)
                        and task_id
                        and task_id != "user_specified"
                    )
                    waiting = (
                        task_result.get("status") in self.WAITING_STATUSES
                        or task_result.get("completion_type") == "clarification_needed"
                    )
                    review_ready = project_task and not waiting and self._ready_for_review(task_result)
                    if review_ready and project_manager:
                        try:
                            await project_manager.mark_task_execution_ready_for_review_async(
                                task_id=task_id,
                                executor_id="runmode",
                                response=task_result.get("message", ""),
                                task_prompt=f"RunMode execution: {task_data['name']}",
                                context={
                                    "source": "runmode_continuous",
                                    **observed_changes(task_result),
                                },
                                **({"claim_id": claim.owner} if claim.owner else {}),
                            )
                        except StateTransitionError:
                            outcome.reason = "review_rejected"
                            break
                        outcome.submitted += 1
                if waiting or (
                    not self._ready_for_review(task_result)
                    and (
                        task_result.get("status") == "pending_review"
                        or task_result.get("completion_type") == "pending_review"
                    )
                ):
                    reason = "waiting_input" if waiting else "unfinished_execution"
                    outcome.reason = reason
                    if waiting and isinstance(task_result.get("message"), str):
                        outcome.question = task_result["message"]
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "continuous_mode_ending",
                            "data": {"reason": reason, "task_id": task_id},
                        }
                    )
                    self._shutdown_requested = True
                    break
                if review_ready:
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "task_pending_review",
                            "data": {
                                "task_id": task_id,
                                "project_id": project_id,
                                "reason": "runmode_execution_completed",
                            },
                        }
                    )
                    if single_selection:
                        outcome.reason = "pending_review"
                        break
                if single_selection and not review_ready:
                    status = task_result.get("status")
                    if task_result.get("completion_type") == "emergency_stop":
                        outcome.reason = "emergency_stop"
                    elif status in self.TERMINAL_TASK_STATUSES | self.RETRYABLE_TASK_ERROR_STATUSES:
                        outcome.reason = status
                    else:
                        outcome.reason = "unfinished_execution"
                    break
                # Check if we got an LLM empty response error - retry instead of stopping
                if task_result.get("status") == "llm_empty_response_error":
                    consecutive_empty_responses += 1
                    if (
                        consecutive_empty_responses
                        >= self.MAX_CONSECUTIVE_EMPTY_RESPONSES
                    ):
                        logger.error(
                            "LLM returned %s empty responses in a row; "
                            "ending continuous mode.",
                            consecutive_empty_responses,
                        )
                        outcome.reason = "llm_empty_response_error"
                        await self._emit_event(
                            {
                                "type": "message",
                                "role": "system",
                                "content": (
                                    "LLM returned empty responses "
                                    f"{consecutive_empty_responses} times in a "
                                    "row. Ending continuous mode."
                                ),
                                "category": MessageCategory.ERROR,
                            }
                        )
                        self._shutdown_requested = True
                        break
                    logger.warning(
                        "LLM empty response error in continuous mode. Waiting 30s before retry..."
                    )
                    await self._emit_event(
                        {
                            "type": "message",
                            "role": "system",
                            "content": "LLM returned empty response. Waiting 30s before retrying...",
                            "category": MessageCategory.ERROR,
                        }
                    )
                    await asyncio.sleep(30)
                    continue  # Retry the loop (will pick up same or next task)
                consecutive_empty_responses = 0

                # The model asked for an emergency stop.
                if task_result.get("completion_type") == "emergency_stop":
                    outcome.reason = "emergency_stop"
                    logger.warning("RunMode: emergency stop requested by the model.")
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "continuous_mode_ending",
                            "data": {"reason": "emergency_stop"},
                        }
                    )
                    self._shutdown_requested = True
                    break

                task_status = task_result.get("status")

                # The next task cannot do better: end instead of spinning.
                if task_status in self.TERMINAL_TASK_STATUSES:
                    outcome.reason = task_status
                    logger.warning(
                        "RunMode: task ended with status %s; ending continuous mode.",
                        task_status,
                    )
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "continuous_mode_ending",
                            "data": {"reason": task_status},
                        }
                    )
                    self._shutdown_requested = True
                    break

                # Errors that may be transient: pause, and give up when they
                # keep coming. The engine reports them with any completion type.
                if task_status in self.RETRYABLE_TASK_ERROR_STATUSES:
                    consecutive_task_errors += 1
                    logger.error(
                        f"Error during task execution: {task_result.get('message')}"
                    )
                    if consecutive_task_errors >= self.MAX_CONSECUTIVE_TASK_ERRORS:
                        outcome.reason = task_status
                        await self._emit_event(
                            {
                                "type": "message",
                                "role": "system",
                                "content": (
                                    f"{consecutive_task_errors} tasks failed in a "
                                    "row. Ending continuous mode."
                                ),
                                "category": MessageCategory.ERROR,
                            }
                        )
                        self._shutdown_requested = True
                        break
                    await self._emit_event(
                        {
                            "type": "message",
                            "role": "system",
                            "content": f"Task error: {task_result.get('message')}. Continuing with next task...",
                            "category": MessageCategory.ERROR,
                        }
                    )
                    # Small delay before continuing to avoid rapid error loops
                    await asyncio.sleep(2)
                else:
                    consecutive_task_errors = 0

                if review_ready:
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "continuous_project_task_done",
                            "data": {"task_id": task_id, "project_id": project_id},
                        }
                    )
                    continue

                # Check if we should exit continuous mode based on the result
                if not project_task and task_result.get("completion_type") == "user_specified":
                    outcome.reason = "user_specified"
                    msg_content = "RunMode: User-specified task completed, waiting for further instructions."
                    await self._emit_event(
                        {
                            "type": "message",
                            "role": "system",
                            "content": msg_content,
                            "category": MessageCategory.SYSTEM,
                        }
                    )
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "continuous_mode_ending",
                            "data": {"reason": "user_specified_task_completed"},
                        }
                    )
                    self._shutdown_requested = True
                    break

                if project_task and task_status not in self.RETRYABLE_TASK_ERROR_STATUSES:
                    # An unrecognized engine outcome cannot release and immediately
                    # re-run the same project task indefinitely.
                    outcome.reason = "unfinished_execution"
                    break

                # If this was the user-specified task, clear it after execution
                # so we can move on to other tasks
                if specified_task_name and task_data["name"] == specified_task_name:
                    specified_task_name = None
                    task_description = None

                # Run health check
                await self._health_check()

            logger.debug("RunMode: Exiting continuous mode main loop")

        except RunStopped as exc:
            outcome.reason = exc.decision.status
        except KeyboardInterrupt:
            logger.info("RunMode: Keyboard interrupt received during continuous mode.")
            outcome.reason = "interrupted"
            self._shutdown_requested = True
            await self._emit_event(
                {
                    "type": "message",
                    "role": "system",
                    "content": "RunMode: Keyboard interrupt received, initiating graceful shutdown...",
                    "category": MessageCategory.SYSTEM,
                }
            )
            await self._emit_event(
                {
                    "type": "status",
                    "status_type": "run_interrupted",
                    "data": {"reason": "user_keyboard_interrupt_continuous"},
                }
            )
        except Exception as e:
            outcome.reason = "error"
            logger.error(
                f"RunMode: Continuous operation error: {str(e)}", exc_info=True
            )
            await self._emit_event(
                {
                    "type": "error",
                    "source": "runmode_continuous",
                    "message": f"Continuous operation error: {str(e)}",
                    "details": {"traceback": traceback.format_exc()},
                }
            )
            raise

    async def _get_next_task_data(
        self,
        specified_task_name: Optional[str],
        task_description: Optional[str],
        project_id: Optional[str] = None,
        use_dag: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Helper to prepare task data for execution.

        Args:
            specified_task_name: Optional name of specific task
            task_description: Optional description for task
            project_id: Optional project ID to scope task selection
            use_dag: If True, use DAG-based selection (respects dependencies)

        Returns:
            Dictionary with task data or None if no task available
        """
        if specified_task_name:
            # Check if it's an existing task
            try:
                task = await asyncio.to_thread(
                    self.core.project_manager.get_task_by_title, specified_task_name, project_id
                )
                if task:
                    # Return data from existing task
                    return self._task_to_data(task, task_description)
            except Exception as e:
                logger.debug(f"Could not find task '{specified_task_name}': {e}")
            else:
                # Return data for user-specified task
                return {
                    "name": specified_task_name,
                    "description": task_description
                    or f"Complete the task: {specified_task_name}",
                    "context": {
                        "id": "user_specified",
                        "project_id": None,
                        "priority": 1,
                        "metadata": {},
                        "status": "active",
                        "progress": 0,
                        "due_date": None,
                        "phase": "pending",
                        "blueprint_id": None,
                    },
                }

        # Get next task from project manager
        try:
            next_task = None

            # Try DAG-based selection first if project_id is provided
            if use_dag and project_id:
                try:
                    next_task = await self.core.project_manager.get_next_task_dag_async(
                        project_id
                    )
                    if next_task:
                        logger.debug(f"DAG scheduler selected task: {next_task.title}")
                except Exception as e:
                    logger.debug(f"DAG selection failed, falling back: {e}")

            # Fall back to legacy selection
            if not next_task:
                next_task = await self.core.project_manager.get_next_task_async(
                    project_id
                )

            if next_task:
                return self._task_to_data(next_task)

        except Exception as e:
            logger.debug(f"Error getting next task: {e}")
            if project_id:
                raise

        return None

    def _task_to_data(
        self, task, description_override: Optional[str] = None
    ) -> Dict[str, Any]:
        """Convert a Task object to task data dictionary.

        Args:
            task: Task object from ProjectManager
            description_override: Optional description to use instead of task.description

        Returns:
            Dictionary with task data for execution
        """
        return {
            "name": task.title,
            "description": description_override
            if description_override
            else task.description,
            "context": {
                "id": task.id,
                "project_id": task.project_id,
                "priority": task.priority,
                "metadata": turn_metadata(getattr(task, "metadata", {})),
                "status": task.status.value,
                "progress": getattr(task, "progress", 0),
                "due_date": task.due_date,
                # ITUV/Blueprint fields
                "phase": getattr(task, "phase", None),
                "phase_value": task.phase.value
                if hasattr(task, "phase") and task.phase
                else "pending",
                "blueprint_id": getattr(task, "blueprint_id", None),
                "acceptance_criteria": getattr(task, "acceptance_criteria", []),
                "recipe": getattr(task, "recipe", None),
                "agent_role": getattr(task, "agent_role", None),
                "required_tools": getattr(task, "required_tools", []),
                "skills": getattr(task, "skills", []),
                "effort": getattr(task, "effort", None),
                "value": getattr(task, "value", None),
                "risk": getattr(task, "risk", None),
            },
        }

    async def _health_check(self) -> None:
        """Perform periodic health checks of system resources."""
        current_time = datetime.now()
        if current_time - self.last_health_check >= self.health_check_interval:
            try:
                logger.debug(f"Running health check at {current_time}")
                # Check system resources if available
                memory_usage = 0
                cpu_usage = 0

                if hasattr(self.core, "diagnostics"):
                    memory_usage = getattr(
                        self.core.diagnostics, "get_memory_usage", lambda: 0
                    )()
                    cpu_usage = getattr(
                        self.core.diagnostics, "get_cpu_usage", lambda: 0
                    )()

                if memory_usage > 90 or cpu_usage > 90:
                    msg_content = f"RunMode Warning: High resource usage - Memory {memory_usage}%, CPU {cpu_usage}%"
                    await self._emit_event(
                        {
                            "type": "message",
                            "role": "system",
                            "content": msg_content,
                            "category": MessageCategory.ERROR,
                        }
                    )
                    await self._emit_event(
                        {
                            "type": "status",
                            "status_type": "health_check_warning",
                            "data": {
                                "memory_usage": memory_usage,
                                "cpu_usage": cpu_usage,
                            },
                        }
                    )

                self.last_health_check = current_time

            except Exception as e:
                logger.error(f"Health check error: {str(e)}")
                await self._emit_event(
                    {"type": "error", "source": "health_check", "message": str(e)}
                )

    async def _graceful_shutdown(self, outcome: dict[str, Any] | None = None) -> None:
        """Perform graceful shutdown of RunMode."""
        logger.debug("Starting graceful shutdown")
        await self._emit_event(
            {
                "type": "message",
                "role": "system",
                "content": "RunMode: Starting graceful shutdown.",
                "category": MessageCategory.SYSTEM,
            }
        )
        await self._emit_event(
            {
                "type": "message",
                "role": "system",
                "content": "RunMode: Completing current tasks before shutdown...",
                "category": MessageCategory.SYSTEM,
            }
        )

        # Clean up state
        await self._cleanup()

        # Reset continuous mode flag explicitly
        self.continuous_mode = False

        logger.debug("Graceful shutdown completed")
        await self._emit_event(
            {
                "type": "message",
                "role": "system",
                "content": "RunMode: Graceful shutdown completed.",
                "category": MessageCategory.SYSTEM,
            }
        )
        await self._emit_event(
            {
                "type": "status", "status_type": "shutdown_completed",
                "data": {
                    "summary": (
                        "Waiting for an answer."
                        if outcome["status"] == "waiting_input" else outcome["message"]
                    )
                } if outcome else {},
            }
        )

    async def _execute_task(
        self,
        name: str,
        description: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Execute a task using the Engine's run_task method.

        This method delegates the actual task execution to Engine.run_task,
        which handles all LLM interaction, action parsing, and execution.

        Args:
            name: Name of the task
            description: Task description
            context: Optional task context

        Returns:
            Dictionary with task execution results
        """
        # Set current task name for external reference
        self.current_task_name = name

        # Log task details
        logger.debug(f"Executing task: {name}")
        logger.debug(f"Description: {description}")

        # Prepare task prompt
        task_prompt = (
            f"Execute task: {name}\n"
            f"Description: {description or f'Complete the task: {name}'}\n"
            "When the task acceptance criteria are satisfied, call the finish_task "
            "tool with status done. Do not emit TASK_COMPLETED as plain text."
        )

        # Add context as formatted text if provided
        if context:
            context_str = "\n".join(
                f"{k}: {v}" for k, v in context.items() if k not in ["metadata"]
            )
            if context_str:
                task_prompt += f"\nContext: {context_str}"

            # Add metadata as a separate section if it exists
            if "metadata" in context and context["metadata"]:
                metadata_str = "\n".join(
                    f"{k}: {v}" for k, v in context["metadata"].items()
                )
                if metadata_str:
                    task_prompt += f"\nMetadata: {metadata_str}"

        try:
            # Check if Engine is available
            if not hasattr(self.core, "engine") or not self.core.engine:
                error_msg = "Engine not available. Cannot execute task without Engine."
                logger.error(error_msg)
                await self._emit_event(
                    {
                        "type": "error",
                        "source": "runmode_task_execution",
                        "message": error_msg,
                    }
                )
                return {
                    "status": "error",
                    "message": error_msg,
                    "completion_type": "error",
                }

            # Track the last assistant buffer so we can forward *only* new text when
            # providers send cumulative chunks (e.g. some Gemini / Llama endpoints).
            last_assistant_chunk: str = ""
            assistant_chunk_forwarded = False

            async def message_callback(
                message: str, message_type: str, action_name: Optional[str] = None
            ) -> None:
                """Unified callback invoked by Engine during run_task for **all** message types."""

                # ------------------------------------------------------------------
                # 1. Live assistant streaming – forward to Core streaming handler
                # ------------------------------------------------------------------
                if message_type == "assistant":
                    nonlocal assistant_chunk_forwarded, last_assistant_chunk

                    # Compute delta if backend sends the full buffer each time.
                    new_part = message
                    if message.startswith(last_assistant_chunk):
                        new_part = message[len(last_assistant_chunk) :]
                    last_assistant_chunk = message

                    if new_part:
                        # Forward the *new* part to Core so that the UI receives a
                        # single, de-duplicated stream of text chunks. Use the
                        # standard "assistant" message_type so downstream renderers
                        # (TUI/web) treat this as primary assistant content rather
                        # than an opaque "text" subtype.
                        try:
                            await self.core._handle_stream_chunk(
                                new_part, message_type="assistant", role="assistant"
                            )
                        except Exception:
                            pass  # Never break RunMode on UI errors
                        else:
                            assistant_chunk_forwarded = True
                    return  # Assistant handled – skip further processing

                # ------------------------------------------------------------------
                # 1b. Reasoning stream – route via Core so TUI renders sidebar
                # ------------------------------------------------------------------
                if message_type == "reasoning":
                    try:
                        await self.core._handle_stream_chunk(
                            message, message_type="reasoning", role="assistant"
                        )
                    except Exception:
                        pass
                    return

                # ------------------------------------------------------------------
                # 2. Tool output, errors, system notes – emit as regular events
                # ------------------------------------------------------------------

                # Determine role & category
                role = "system"
                category = MessageCategory.SYSTEM

                if message_type in [
                    "tool_result",
                    "tool_error",
                    "tool_output",
                    "tool_input",
                ]:
                    is_error = message_type == "tool_error"
                    category = (
                        MessageCategory.ERROR
                        if is_error
                        else MessageCategory.SYSTEM_OUTPUT
                    )

                    tool_type = message_type.replace("_", " ").title()
                    if action_name:
                        message = f"{tool_type} ({action_name}):\n{message}"
                    else:
                        message = f"{tool_type}:\n{message}"

                elif message_type == "error":
                    category = MessageCategory.ERROR

                await self._emit_event(
                    {
                        "type": "message",
                        "role": role,
                        "content": message,
                        "category": category,
                        "metadata": {"tool_name": action_name} if action_name else {},
                    }
                )

            logger.debug("Using Engine.run_task method")

            # The task prompt asks for finish_task. Legacy TASK_COMPLETED phrase
            # handling remains in Engine.run_task for backwards compatibility only.
            completion_phrases = [
                self.NEED_USER_CLARIFICATION_PHRASE,
                self.EMERGENCY_STOP_PHRASE,
            ]

            # Extract task_id from context if available
            task_id = context.get("id") if context else None
            if task_id == "user_specified":
                task_id = f"user_task_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

            # ------------------------------------------------------------------
            # Call Engine.run_task – streaming enabled via Engine.settings;
            # assistant chunks arrive through *message_callback* above.
            # ------------------------------------------------------------------
            agent_override = context.get("agent_id") if context else None
            agent_role = context.get("agent_role") if context else None
            run_task_kwargs: Dict[str, Any] = {
                "task_prompt": task_prompt,
                "max_iterations": self.max_iterations,
                "task_context": context,
                "task_id": task_id,
                "task_name": name,
                "completion_phrases": completion_phrases,
                # The Engine's generic event bus includes the full task prompt
                # and context. A resumed turn contains a private operator reply.
                "enable_events": not self._is_session_goal_context(context)
                and "clarification_answer" not in (context or {}),
                "message_callback": message_callback,
                "agent_id": agent_override,
                "agent_role": agent_role,
            }
            run_token_budget = context.get("run_token_budget") if context else None
            if run_token_budget is not None:
                run_task_kwargs["token_budget"] = run_token_budget
            if self.api_client_override is not None:
                run_task_kwargs["api_client_override"] = self.api_client_override
            if self.model_config_override is not None:
                run_task_kwargs["model_config_override"] = self.model_config_override
            async with project_turn(self.core, run_task_kwargs):
                result = await self.core.engine.run_task(**run_task_kwargs)
                provider_error_emitted = await self._emit_provider_error_message(result)
                completion_type = self._determine_completion_type(name, context, result)

                # Non-streaming providers return the final assistant text without
                # invoking message_callback. Forward that result once so transcript
                # consumers see the same final message as streaming providers.
                final_assistant_response = result.get("assistant_response", "")
                if (
                    isinstance(final_assistant_response, str)
                    and final_assistant_response
                    and not assistant_chunk_forwarded
                    and not provider_error_emitted
                    and completion_type != "clarification_needed"
                ):
                    try:
                        await self.core._handle_stream_chunk(
                            final_assistant_response,
                            message_type="assistant",
                            role="assistant",
                        )
                    except Exception:
                        pass  # Never break RunMode on UI errors
                    else:
                        assistant_chunk_forwarded = True

                # Ensure any active streaming message is finalised so UI gets a single completed panel
                try:
                    finalized_msg = self.core.finalize_streaming_message()
                    if finalized_msg:
                        logger.debug(
                            f"Finalized streaming message: {finalized_msg.get('content', '')[:50]}..."
                        )
                except Exception as e:
                    logger.warning(
                        f"Error finalizing streaming message: {e}"
                    )  # Log the error instead of silently passing

            # Log completion
            logger.info(
                f"Task '{name}' finished with Engine - status: {result.get('status')}"
            )

            if completion_type == "clarification_needed":
                prompt = (
                    result.get("question") or result.get("assistant_response")
                    or result.get("message") or ""
                )
                clarification = await self._persist_clarification_request(
                    context, prompt
                )

                await self._emit_event(
                    {
                        "type": "status",
                        "status_type": "clarification_needed",
                        "data": shared_status("clarification_needed", {
                            "task_id": (context or {}).get("task_id")
                            or (context or {}).get("id"),
                            "clarification": clarification,
                        }),
                    }
                )

                return {
                    "status": "waiting_input",
                    "message": prompt,
                    "completion_type": completion_type,
                    "metadata": context.get("metadata", {}) if context else {},
                    "iterations": result.get("iterations", 0),
                    "execution_time": result.get("execution_time", 0),
                    "finish_status": result.get("finish_status"),
                    "finish_summary": result.get("finish_summary"),
                    "action_results": result.get("action_results", []),
                    "usage": result.get("usage", {}),
                }

            # Create standardized return format
            return {
                "status": result.get("status", "unknown"),
                "message": result.get("assistant_response", ""),
                "completion_type": completion_type,
                "metadata": context.get("metadata", {}) if context else {},
                "iterations": result.get("iterations", 0),
                "execution_time": result.get("execution_time", 0),
                "finish_status": result.get("finish_status"),
                "finish_summary": result.get("finish_summary"),
                "action_results": result.get("action_results", []),
                "usage": result.get("usage", {}),
                "error": result.get("error"),
                "recoverable": result.get("recoverable"),
            }

        except ProjectTurnError as exc:
            logger.warning("Project task admission failed: %s", type(exc.__cause__).__name__)
            return {"status": "failed", "message": str(exc), "completion_type": "error"}
        except Exception as e:
            # Handle LLMEmptyResponseError with specific user guidance
            from penguin.utils.errors import LLMEmptyResponseError

            if isinstance(e, LLMEmptyResponseError):
                error_msg = str(e)
                logger.error(f"LLM empty response error: {error_msg}")

                # Provide helpful guidance to the user
                user_message = (
                    f"I encountered an error - the model returned empty responses.\n\n"
                    f"This may indicate:\n"
                    f"  1. Context window exceeded (conversation too long)\n"
                    f"  2. API quota or rate limit reached\n"
                    f"  3. Model refusing to respond\n\n"
                    f"Try starting a new conversation or checking your API status."
                )

                await self._emit_event(
                    {
                        "type": "error",
                        "source": "llm_empty_response",
                        "message": user_message,
                        "details": {"error": error_msg},
                    }
                )

                return {
                    "status": "llm_empty_response_error",
                    "message": user_message,
                    "completion_type": "llm_empty_response_error",
                }

            # Handle other execution errors
            error_msg = f"Error executing task: {str(e)}"
            logger.error(error_msg)
            logger.exception("Traceback for task execution error:")

            await self._emit_event(
                {
                    "type": "error",
                    "source": "execute_task",
                    "message": error_msg,
                    "details": {"traceback": traceback.format_exc()},
                }
            )

            return {"status": "error", "message": error_msg, "completion_type": "error"}

    _ready_for_review = staticmethod(ready_for_review)

    def _determine_completion_type(
        self, name: str, context: Optional[Dict[str, Any]], result: Dict[str, Any]
    ) -> str:
        """
        Determine the completion type based on the task and result.

        Args:
            name: Task name
            context: Task context
            result: Task execution result

        Returns:
            Completion type string
        """
        status = result.get("status", "")
        if status in self.TERMINAL_TASK_STATUSES | self.RETRYABLE_TASK_ERROR_STATUSES:
            return "task"
        response = result.get("assistant_response") or ""
        if self.EMERGENCY_STOP_PHRASE in response:
            return "emergency_stop"
        if status in self.WAITING_STATUSES or self.NEED_USER_CLARIFICATION_PHRASE in response:
            return "clarification_needed"

        # Check for user-specified tasks
        if name == "user_specified_task" or name == "determine_next_step":
            return "user_specified"

        if context and context.get("id") == "user_specified":
            return "user_specified"

        # Check Engine result status (from finish_task tool)
        if status == "pending_review":
            return "pending_review"

        # Standard task completion (via finish_task tool)
        return "task"
