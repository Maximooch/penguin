"""Background agent execution for parallel multi-agent workflows.

This module provides the AgentExecutor class for running multiple agents
concurrently on one owning event loop.
"""

import asyncio
import logging
import math
import sqlite3
import time
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.core_runtime.conversation_gate import (
    child_turn_admission,
    lend_to_children,
)
from penguin.llm import provider_limiter
from penguin.multi.aggregation import active_root_turn, forget_child, record_child
from penguin.multi.diagnostics import ChildAttempts, ChildMetrics
from penguin.multi.followups import FollowUpQueue
from penguin.multi.outcomes import (
    AgentExecutionOutcome,
    AgentState,
    ChildExecutionOutcome,
    classify_agent_result,
)
from penguin.multi.progress import execution_ids, record_observation
from penguin.multi.records import AgentTaskRecord
from penguin.multi.scheduler import ChildScheduler, ChildSlot

if TYPE_CHECKING:
    from penguin.multi.controller import AgentTreeController

__all__ = [
    "AgentExecutionOutcome",
    "AgentExecutor",
    "AgentState",
    "AgentTask",
    "classify_agent_result",
    "current_agent_task",
    "ensure_child_slot",
    "get_executor",
    "set_executor",
]

logger = logging.getLogger(__name__)


@dataclass
class AgentTask:
    """Represents a background agent task."""

    agent_id: str
    prompt: str
    state: AgentState = AgentState.PENDING
    result: str | None = None
    error: str | None = None
    task: asyncio.Task | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    started_at: float | None = None
    finished_at: float | None = None
    _task_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    created_at: float = field(default_factory=time.time)
    outcome: AgentExecutionOutcome | None = None
    execution_timeout: float | None = None
    token_budget: int | None = None
    runtime_id: str | None = None
    restarts_task_id: str | None = None
    follow_up_message_id: str | None = None
    persistence_error: bool = False
    stored_outcome: ChildExecutionOutcome | None = None
    ancestors: tuple[str, ...] = ()
    parent_turn_id: str | None = field(default_factory=lambda: active_root_turn()[2])
    slot: ChildSlot | None = field(default=None, repr=False)
    raw_result: Any = None
    ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    attempts: ChildAttempts = field(default_factory=ChildAttempts, repr=False)
    execution_ids: tuple[str | None, str | None] = field(
        default_factory=execution_ids, repr=False
    )

    @property
    def task_id(self) -> str:
        """Identify this execution even after the agent accepts another task."""
        return self._task_id

    @classmethod
    def restored(cls, record: AgentTaskRecord) -> "AgentTask":
        """Read a settled turn without reloading the full evidence or running it."""
        if not AgentState(record.state).terminal:
            raise ValueError("A live execution cannot be restored as a terminal task")
        task = cls(
            agent_id=record.agent_id,
            prompt="",
            state=AgentState(record.state),
            runtime_id=record.runtime_id,
            restarts_task_id=record.restarts_task_id,
            execution_timeout=record.execution_timeout,
            started_at=record.started_at,
            finished_at=record.ended_at,
            created_at=record.created_at,
            stored_outcome=record.outcome,
            ancestors=(record.parent_task_id,) if record.parent_task_id else (),
            metadata={"runtime_id": record.runtime_id, "session_id": record.session_id},
        )
        task._task_id = record.task_id
        task.parent_turn_id = record.parent_turn_id
        return task


_CURRENT_AGENT_TASK: ContextVar[AgentTask | None] = ContextVar(
    "penguin_agent_task", default=None
)


def current_agent_task() -> AgentTask | None:
    """Identify the parent execution independently of display name or agent ID."""
    return _CURRENT_AGENT_TASK.get()


async def ensure_child_slot() -> None:
    """A timed wait may return to its caller before a slot becomes available."""
    current = current_agent_task()
    if current and current.slot:
        await current.slot.resume()


class AgentExecutor:
    """Executes multiple agents in parallel with concurrency control.

    This class owns background tasks and shares a FIFO scheduler across roots.

    Usage:
        executor = AgentExecutor(core, max_concurrent=5)

        # Spawn agents and get futures
        task_ids = await executor.spawn_agents([
            ("researcher", "Research topic X"),
            ("implementer", "Implement feature Y"),
        ])

        # Wait for specific agent
        result = await executor.wait_for(task_ids[0])

        # Wait for all agents
        results = await executor.wait_for_all(task_ids)

        # Check status
        status = executor.get_status("researcher")
    """

    def __init__(
        self,
        core: Any,
        max_concurrent: int | None = None,
        *,
        scheduler: ChildScheduler | None = None,
    ):
        """Initialize the executor.

        Args:
            core: PenguinCore instance for agent execution
            max_concurrent: Maximum concurrent agents (default from env or 10)
        """
        self._core = core
        self.owner: AgentTreeController | None = None
        self._closing = False
        self.scheduler = scheduler or ChildScheduler(max_concurrent)
        self.metrics = ChildMetrics()
        self.followups = FollowUpQueue(self)
        self._max_concurrent = self.scheduler.limit
        self._tasks: dict[str, AgentTask] = {}
        self._history: dict[str, AgentTask] = {}
        self._paused: set[str] = set()
        self._lock = asyncio.Lock()

    @property
    def max_concurrent(self) -> int:
        """Maximum concurrent agent count."""
        return self._max_concurrent

    @property
    def running_count(self) -> int:
        """Number of currently running agents."""
        return sum(1 for t in self._tasks.values() if t.state == AgentState.RUNNING)

    @property
    def pending_count(self) -> int:
        """Number of pending agents."""
        return len(self.followups.records) + sum(
            1 for t in self._tasks.values() if t.state == AgentState.PENDING
        )

    @property
    def closing(self) -> bool:
        """Block promotions once shutdown has begun."""
        return self._closing

    def _owned_attempts(self) -> list[AgentTask]:
        return [*self._tasks.values(), *self.followups.records.values()]

    async def spawn_agent(
        self,
        agent_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Spawn a single agent as a background task.

        Args:
            agent_id: Unique identifier for the agent
            prompt: Initial prompt for the agent
            metadata: Optional metadata for the task

        Returns:
            The agent_id for tracking

        Raises:
            ValueError: If agent_id is busy or paused
        """
        await self.submit(agent_id, prompt, metadata)
        return agent_id

    async def submit(
        self,
        agent_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
        *,
        execution_timeout: float | None = None,
        restarts_task_id: str | None = None,
    ) -> AgentTask:
        """Start a new, independently tracked turn for a non-busy agent."""
        if execution_timeout is not None and (
            type(execution_timeout) not in (int, float)
            or not math.isfinite(execution_timeout)
            or execution_timeout <= 0
        ):
            raise ValueError("execution_timeout must be a positive finite number")
        async with self._lock:
            record = self.prepare(agent_id, prompt, metadata)
            record.execution_timeout = execution_timeout
            record.restarts_task_id = restarts_task_id
            try:
                self.register(record)
            except BaseException:
                self.discard(record)
                raise
            record.ready.set()
            return record

    def prepare(
        self,
        agent_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
        *,
        queued: bool = False,
    ) -> AgentTask:
        """Reserve an event-loop task privately before publishing any child state."""
        if self._closing:
            raise RuntimeError("Agent executor is shutting down")
        if self.owner and agent_id in self.owner.retiring:
            raise ValueError("Agent is being deleted")
        runtime = self.owner.runtimes.get(agent_id) if self.owner else None
        if runtime is not None and runtime.single_turn:
            raise ValueError("A single-turn agent cannot accept more tasks")
        if self.is_paused(agent_id):
            raise ValueError(f"Agent '{agent_id}' is paused")
        previous = self._tasks.get(agent_id)
        if not queued and (
            (previous is not None and not previous.state.terminal)
            or self.followups.has(agent_id)
        ):
            raise ValueError(f"Agent '{agent_id}' already exists and is busy")
        record = AgentTask(agent_id=agent_id, prompt=prompt, metadata=metadata or {})
        parent = current_agent_task()
        if parent and self._tasks.get(parent.agent_id) is parent:
            record.ancestors = (*parent.ancestors, parent.task_id)
        with self.owner.activate() if self.owner else nullcontext():
            coroutine = self._run_agent(record)
            try:
                record.task = asyncio.create_task(coroutine)
            except BaseException:
                coroutine.close()
                raise
        return record

    def register(self, record: AgentTask) -> None:
        """Publish a prepared task while execution is still gated by admission."""
        if self.owner:
            runtime = self.owner.runtimes.get(record.agent_id)
            if runtime:
                record.runtime_id = runtime.runtime_id
                record.metadata["runtime_id"] = runtime.runtime_id
                # Delegation metadata cannot change a child's execution scope.
                record.metadata.update(
                    session_id=runtime.session_id,
                    directory=runtime.directory,
                    agent_mode=runtime.agent_mode,
                )
                if self.owner.store:
                    self.owner.control_monitor.arm()
                    prior = self._tasks.get(record.agent_id)
                    if prior and prior.persistence_error:
                        self._persist(prior)
                    self.owner.store.start_task(
                        AgentTaskRecord.snapshot(record, runtime), record.prompt
                    )
                    if (
                        prior
                        and prior.state.terminal
                        and not prior.persistence_error
                        and record.state != AgentState.QUEUED
                    ):
                        self._history.pop(prior.task_id, None)
        self._history[record.task_id] = record
        if record.state == AgentState.QUEUED:
            self.followups.records[record.task_id] = record
        else:
            self._tasks[record.agent_id] = record
        record_child(self, record)

    def activate_follow_up(self, record: AgentTask) -> None:
        """Publish a committed queued-to-pending transition before opening its gate."""
        prior = self._tasks.get(record.agent_id)
        if prior and prior.state.terminal and not prior.persistence_error:
            self._history.pop(prior.task_id, None)
        record.state = AgentState.PENDING
        self._tasks[record.agent_id] = record
        record.ready.set()

    def _persist(self, record: AgentTask) -> None:
        """Keep private evidence and the corresponding visible state in one write."""
        if not self.owner or not self.owner.store or record.runtime_id is None:
            return
        runtime = self.owner.runtimes.get(record.agent_id)
        if not runtime or runtime.runtime_id != record.runtime_id:
            return
        saved = self.owner.store.advance_task(
            AgentTaskRecord.snapshot(record, runtime), record.raw_result
        )
        if not saved:
            raise RuntimeError("Child task no longer owns this execution")
        record.persistence_error = False

    def _settle(self, record: AgentTask, outcome: AgentExecutionOutcome) -> None:
        if record.finished_at is not None:
            return
        self.followups.records.pop(record.task_id, None)
        record.state, record.error = outcome.state, outcome.error
        record.outcome = outcome
        record.finished_at = time.time()
        try:
            self._persist(record)
        except Exception as error:
            record.persistence_error = True
            logger.error(
                "Child task result pending persistence task_id=%s cause=%s",
                record.task_id,
                type(error).__name__,
            )
        try:
            self.metrics.settle(record, self.scheduler.stats())
        except Exception as error:
            logger.warning(
                "Child diagnostics unavailable task_id=%s cause=%s",
                record.task_id,
                type(error).__name__,
            )

        if not record.persistence_error:
            if self._tasks.get(record.agent_id) is not record and record.runtime_id:
                self._history.pop(record.task_id, None)
            self.followups.wake(record.agent_id)

    def retry_pending_writes(self) -> None:
        """Keep a transient settlement failure from blocking later admissions."""
        for record in tuple(self._history.values()):
            if record.persistence_error:
                try:
                    self._persist(record)
                except (OSError, RuntimeError, sqlite3.Error) as error:
                    logger.debug(
                        "Child settlement still blocked task_id=%s cause=%s",
                        record.task_id,
                        type(error).__name__,
                    )
                    continue
                if self._tasks.get(record.agent_id) is not record:
                    self._history.pop(record.task_id, None)

    def restore_latest(self, record: AgentTaskRecord) -> None:
        """Make a historical attempt observable without starting a coroutine."""
        if record.agent_id in self._tasks:
            raise ValueError("Cannot replace an active task during recovery")
        restored = AgentTask.restored(record)
        self._tasks[record.agent_id] = restored
        self._history[record.task_id] = restored

    def task_by_id(self, task_id: str) -> AgentTask | None:
        """Look up one immutable task ID, never an agent-name fallback."""
        task = self._history.get(task_id)
        if task or not self.owner or not self.owner.store:
            return task
        records = self.owner.store.tasks(self.owner.root_id, task_id=task_id)
        if not records or not records[0].outcome.terminal_outcome:
            return None
        return AgentTask.restored(records[0])

    def latest(self, agent_id: str) -> AgentTask | None:
        """Return the current or most recently settled turn for this child."""
        return self._tasks.get(agent_id)

    def discard(self, record: AgentTask) -> None:
        """Roll back an uncommitted admission without affecting another task."""
        forget_child(record)
        self.followups.records.pop(record.task_id, None)
        self._history.pop(record.task_id, None)
        if self._tasks.get(record.agent_id) is record:
            del self._tasks[record.agent_id]
        if record.task is not None:
            record.task.cancel()

    async def spawn_agents(
        self,
        agents: list[tuple[str, str]],
        metadata: dict[str, dict[str, Any]] | None = None,
    ) -> list[str]:
        """Spawn multiple agents in parallel.

        Args:
            agents: List of (agent_id, prompt) tuples
            metadata: Optional dict mapping agent_id to metadata

        Returns:
            List of agent_ids
        """
        metadata = metadata or {}
        agent_ids = []

        for agent_id, prompt in agents:
            aid = await self.spawn_agent(agent_id, prompt, metadata.get(agent_id))
            agent_ids.append(aid)

        return agent_ids

    async def _execute_turn(self, agent_task: AgentTask) -> Any:
        """Use the admitted model and session for both foreground and background."""
        spec = self.owner.runtimes.get(agent_task.agent_id) if self.owner else None
        if spec and spec.environment_id:
            from penguin.multi.environments import child_checkout

            if agent_task.runtime_id != spec.runtime_id:
                raise ValueError("Child environment belongs to another runtime")
            if not asyncio.iscoroutinefunction(
                getattr(self._core, "run_agent_prompt_in_session", None)
            ):
                raise ValueError("Isolated child requires scoped execution")
            async with child_checkout(self._core, spec, agent_task.task_id):
                agent_task.metadata.update(
                    environment_id=spec.environment_id,
                    session_id=spec.session_id,
                    directory=spec.directory,
                    agent_mode=spec.agent_mode,
                )
                return await self._dispatch_prompt(agent_task)
        return await self._dispatch_prompt(agent_task)

    async def _dispatch_prompt(self, agent_task: AgentTask) -> Any:
        if not self.followups.dispatch(agent_task):
            raise asyncio.CancelledError
        # Execute via core.process
        run_scoped = getattr(self._core, "run_agent_prompt_in_session", None)
        if callable(run_scoped) and asyncio.iscoroutinefunction(run_scoped):
            result = await run_scoped(
                agent_task.agent_id,
                agent_task.prompt,
                session_id=agent_task.metadata.get("session_id"),
                directory=agent_task.metadata.get("directory"),
                agent_mode=agent_task.metadata.get("agent_mode"),
            )
        elif asyncio.iscoroutinefunction(getattr(self._core, "send_to_agent", None)):
            result = await self._core.send_to_agent(
                agent_task.agent_id, agent_task.prompt
            )
        elif hasattr(self._core, "process"):
            process_kwargs = {
                "input_data": {"text": agent_task.prompt},
                "agent_id": agent_task.agent_id,
            }
            session_id = agent_task.metadata.get("session_id")
            if isinstance(session_id, str) and session_id.strip():
                process_kwargs["conversation_id"] = session_id.strip()
            result = await self._core.process(**process_kwargs)
        elif hasattr(self._core, "chat"):
            result = await self._core.chat(agent_task.prompt)
        else:
            raise RuntimeError("Core cannot execute child prompts")
        return result

    async def _stop_work(self, record: AgentTask) -> None:
        """Stop owned descendants and processes before acknowledging cancellation."""
        from penguin.multi.disposal import stop_processes

        descendants = [
            task for task in self._owned_attempts() if record.task_id in task.ancestors
        ]
        if descendants:
            await self._cancel_records(descendants)
        spec = self.owner.runtimes.get(record.agent_id) if self.owner else None
        if spec and spec.runtime_id == record.runtime_id:
            try:
                await stop_processes(self._core, spec, task_id=record.task_id)
            except Exception as error:
                record.metadata["cleanup_failed"] = True
                logger.error(
                    "Child process cleanup failed task_id=%s cause=%s",
                    record.task_id,
                    type(error).__name__,
                )

    async def _run_agent(self, agent_task: AgentTask) -> None:
        """Hold capacity only for active work. Deadlines start after admission."""
        token = _CURRENT_AGENT_TASK.set(agent_task)
        try:
            await agent_task.ready.wait()
            agent_task.slot = ChildSlot(self.scheduler)
            spec = self.owner.runtimes.get(agent_task.agent_id) if self.owner else None
            async with child_turn_admission(self._core, spec), agent_task.slot:
                agent_task.state = AgentState.RUNNING
                agent_task.started_at = time.time()
                self._persist(agent_task)
                async with asyncio.timeout(agent_task.execution_timeout) as deadline:
                    result = await self._execute_turn(agent_task)
                # A transport may suppress CancelledError while closing its stream.
                if deadline.expired():
                    raise TimeoutError
                if agent_task.task and agent_task.task.cancelling():
                    raise asyncio.CancelledError
                agent_task.raw_result = result
                agent_task.result = str(result) if result else ""
                outcome = classify_agent_result(result)
                if outcome.state in (
                    AgentState.CANCELLED,
                    AgentState.TIMED_OUT,
                    AgentState.ABORTED,
                ):
                    await self._stop_work(agent_task)
                self._settle(agent_task, outcome)
        except asyncio.CancelledError as error:
            await self._stop_work(agent_task)
            self._settle(agent_task, classify_agent_result(error))
            raise
        except Exception as error:
            if isinstance(error, TimeoutError):
                await self._stop_work(agent_task)
            self._settle(agent_task, classify_agent_result(error))
        except BaseException as error:
            # Control-flow exceptions must still release runtime ownership.
            try:
                await self._stop_work(agent_task)
            finally:
                self._settle(agent_task, classify_agent_result(error))
            raise
        finally:
            _CURRENT_AGENT_TASK.reset(token)

    async def wait_for(
        self,
        agent_id: str,
        timeout: float | None = None,
    ) -> str | None:
        """Wait for a specific agent to complete.

        Args:
            agent_id: The agent to wait for
            timeout: Optional timeout in seconds

        Returns:
            The agent's result or None if not found/failed

        Raises:
            asyncio.TimeoutError: If timeout exceeded
        """
        agent_task = self._tasks.get(agent_id)
        if not agent_task or not agent_task.task:
            return None

        if not await self._observe([agent_task], timeout=timeout):
            raise asyncio.TimeoutError

        return agent_task.result

    async def wait_for_all(
        self,
        agent_ids: list[str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, str | None]:
        """Wait for multiple agents to complete.

        Args:
            agent_ids: List of agent IDs to wait for (None = all)
            timeout: Optional timeout in seconds

        Returns:
            Dict mapping agent_id to result
        """
        if agent_ids is None:
            agent_ids = self.observable_agents()
        records = {aid: self._tasks[aid] for aid in agent_ids if aid in self._tasks}
        if not await self._observe(list(records.values()), timeout=timeout):
            raise asyncio.TimeoutError
        return {aid: record.result for aid, record in records.items()}

    def observable_agents(self) -> list[str]:
        """Exclude a parent and its ancestors from an implicit wait-all."""
        current = current_agent_task()
        if current is None or self._tasks.get(current.agent_id) is not current:
            return list(self._tasks)
        return [
            key
            for key, record in self._tasks.items()
            if current.task_id in record.ancestors
        ]

    def _handoff_targets(self, records: list[AgentTask]) -> set[asyncio.Task]:
        """Include required FIFO predecessors when awaiting a specific follow-up."""
        candidates = {item.task for item in records if item.task}
        for item in records:
            if item.task_id not in self.followups.records:
                continue
            active = self.latest(item.agent_id)
            if active and active.task:
                candidates.add(active.task)
            for prior in self.followups.records.values():
                if prior is item:
                    break
                if prior.agent_id == item.agent_id and prior.task:
                    candidates.add(prior.task)
        return candidates

    async def _observe(
        self, records: list[AgentTask], *, timeout: float | None, first: bool = False
    ) -> bool:
        """Wait without chaining observer cancellation into an owned child."""
        tasks = {record.task for record in records if record.task is not None}
        if not tasks or all(task.done() for task in tasks):
            return True
        current = current_agent_task()
        slot = None
        if current is not None and self._tasks.get(current.agent_id) is current:
            if any(
                record is current or record.task_id in current.ancestors
                for record in records
            ):
                raise ValueError("A child cannot wait on itself or an ancestor")
            slot = current.slot
        store = self.owner.store if self.owner and slot else None
        if store and current:
            record_observation(store, self.owner.root_id, current.task_id, "waiting")
        observing = slot.observe(bounded=timeout is not None) if slot else nullcontext()
        handoff = self._handoff_targets(records) if timeout is None else tasks
        async with observing, lend_to_children(handoff, bounded=timeout is not None):
            done, pending = await asyncio.wait(
                tasks,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED if first else asyncio.ALL_COMPLETED,
            )
        if store and current:
            record_observation(store, self.owner.root_id, current.task_id, "checkpoint")
        return bool(done) if first else not pending

    async def wait_for_change(
        self, agent_ids: list[str], timeout: float | None = None
    ) -> None:
        """Wait for a selected child's termination without polling or cancelling it.

        asyncio.wait does not propagate waiter cancellation to owned child tasks.
        Snapshotting and subscribing happen without an intervening await, so a
        completion between the caller's status read and this call is not lost.
        """
        records = [self._tasks[aid] for aid in agent_ids if aid in self._tasks]
        await self.wait_for_records(records, timeout=timeout)

    async def wait_for_records(
        self, records: list[AgentTask], *, timeout: float | None = None
    ) -> None:
        """Wait on the attempts selected by an observer before any follow-up."""
        await self._observe(records, timeout=timeout, first=True)

    def get_status(self, agent_id: str) -> dict[str, Any] | None:
        """Get status of a specific agent.

        Args:
            agent_id: The agent to check

        Returns:
            Dict with state, result, error, or None if not found
        """
        agent_task = self._tasks.get(agent_id)
        if not agent_task:
            return None
        return self.status_for(agent_task)

    def messaging_status(
        self, agent_id: str, runtime_id: str | None = None
    ) -> dict[str, Any] | None:
        """Merge live progress with the selected durable recipient's queue."""
        from penguin.multi.inbox import AgentInbox
        from penguin.multi.mailbox import AgentMailbox

        mailbox = getattr(getattr(self._core, "engine", None), "agent_mailbox", None)
        live = mailbox.status(agent_id) if isinstance(mailbox, AgentMailbox) else None
        owner = self.owner
        spec = owner.runtimes.get(agent_id) if owner else None
        if not owner or not owner.store:
            return live
        if not spec:
            return None if runtime_id else live
        if runtime_id and runtime_id != spec.runtime_id:
            return None
        saved = AgentInbox(owner.store, owner.root_id, spec.runtime_id).status()
        if live:
            saved["queued_messages"] += live["queued_messages"]
            if not saved["last_delivered_message_id"]:
                saved["last_delivered_message_id"] = live.get(
                    "last_delivered_message_id"
                )
        return {**(live or {}), **saved}

    def status_for(self, agent_task: AgentTask) -> dict[str, Any]:
        """Read one attempt without redirecting stale callers to its replacement."""
        agent_id = agent_task.agent_id
        return {
            "outcome": ChildExecutionOutcome.observe(agent_task).to_dict(),
            "paused": self.is_paused(agent_id),
            "restarts_task_id": agent_task.restarts_task_id,
            "cleanup_failed": bool(agent_task.metadata.get("cleanup_failed")),
            "persistence_error": agent_task.persistence_error,
            "created_at": agent_task.created_at,
            "agent_id": agent_task.agent_id,
            "task_id": agent_task.task_id,
            "parent_task_id": agent_task.ancestors[-1]
            if agent_task.ancestors
            else None,
            "scheduler_phase": agent_task.slot.phase if agent_task.slot else None,
            "state": agent_task.state.value,
            "result": agent_task.result,
            "error": agent_task.error,
            "metadata": agent_task.metadata,
            "started_at": agent_task.started_at,
            "finished_at": agent_task.finished_at,
            "messaging": self.messaging_status(agent_id, agent_task.runtime_id),
        }

    def get_all_status(self) -> dict[str, dict[str, Any]]:
        """Get status of all agents.

        Returns:
            Dict mapping agent_id to status dict
        """
        return {aid: self.get_status(aid) for aid in self._tasks}

    async def _cancel_records(self, records: list[AgentTask]) -> int:
        selected = [
            record
            for record in records
            if record.task is not None
            and not record.task.done()
            and not record.state.terminal
        ]
        current = asyncio.current_task()
        if any(record.task is current for record in selected):
            raise ValueError("An agent cannot await its own cancellation")
        for record in selected:
            if record.task is not None and not record.task.cancelling():
                record.task.cancel()
        if selected:
            await asyncio.wait([record.task for record in selected if record.task])
        for record in selected:
            if record.task is not None and record.task.cancelled():
                # A queued coroutine may have been cancelled before first entry.
                self._settle(record, classify_agent_result(asyncio.CancelledError()))
        return sum(record.state == AgentState.CANCELLED for record in selected)

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel one immutable execution and its active descendant attempts."""
        target = self._history.get(task_id)
        if not target or target.state.terminal:
            return False
        selected = [
            record
            for record in self._owned_attempts()
            if record is target or task_id in record.ancestors
        ]
        await self._cancel_records(selected)
        return target.state == AgentState.CANCELLED

    async def cancel(self, agent_id: str) -> bool:
        """Cancel a recipient's active and queued work, including descendants."""
        owned = self._owned_attempts()
        targets = {
            item.task_id
            for item in owned
            if item.agent_id == agent_id and not item.state.terminal
        }
        return bool(
            await self._cancel_records(
                [
                    item
                    for item in owned
                    if item.task_id in targets or targets.intersection(item.ancestors)
                ]
            )
        )

    async def cancel_all(self) -> int:
        """Signal all tasks before yielding so queued turns cannot slip through."""
        return await self._cancel_records(self._owned_attempts())

    async def shutdown(self) -> int:
        """Cancel and await every unfinished background agent.

        Returns:
            Number of tasks cancelled during shutdown.
        """

        self._closing = True
        cancelled = await self.cancel_all()
        unfinished = [
            agent_task.task
            for agent_task in self._owned_attempts()
            if agent_task.task is not None and not agent_task.task.done()
        ]
        if unfinished:
            await asyncio.gather(*unfinished, return_exceptions=True)
        for record in self._history.values():
            if record.persistence_error:
                self._persist(record)
        return cancelled

    def is_paused(self, agent_id: str) -> bool:
        """Read a runtime admission gate independent of a turn's actual state."""
        spec = self.owner.runtimes.get(agent_id) if self.owner else None
        if spec and self.owner and self.owner.store:
            return self.owner.store.paused(spec.runtime_id)
        return agent_id in self._paused

    def _set_paused(self, agent_id: str, paused: bool) -> bool:
        spec = self.owner.runtimes.get(agent_id) if self.owner else None
        if spec is None and agent_id not in self._tasks:
            return False
        if spec and self.owner and self.owner.store:
            self.owner.store.set_paused(spec.runtime_id, paused)
        if paused:
            self._paused.add(agent_id)
        else:
            self._paused.discard(agent_id)
            self.followups.wake(agent_id)
        return True

    def pause(self, agent_id: str) -> bool:
        """Close admission without signalling currently running work."""
        return self._set_paused(agent_id, True)

    def resume(self, agent_id: str) -> bool:
        """Allow new tasks without replaying any prior assignment."""
        return self._set_paused(agent_id, False)

    def detach(self, agent_id: str) -> None:
        """Drop a retired agent's latest handle while preserving attempt history."""
        self.cleanup(agent_id)
        self._paused.discard(agent_id)

    def cleanup(self, agent_id: str) -> bool:
        """Remove a completed agent from tracking.

        Args:
            agent_id: The agent to remove

        Returns:
            True if removed
        """
        if agent_id in self._tasks:
            agent_task = self._tasks[agent_id]
            if agent_task.state.terminal:
                del self._tasks[agent_id]
                return True
        return False

    def cleanup_all(self) -> int:
        """Remove all completed agents from tracking.

        Returns:
            Number of agents cleaned up
        """
        cleaned = 0
        for agent_id in list(self._tasks.keys()):
            if self.cleanup(agent_id):
                cleaned += 1
        return cleaned

    def get_stats(self) -> dict[str, Any]:
        """Get executor statistics.

        Returns:
            Dict with counts and settings
        """
        state_counts = {state.value: 0 for state in AgentState}
        for agent_task in self._tasks.values():
            state_counts[agent_task.state.value] += 1

        scheduler = self.scheduler.stats()
        return {
            "max_concurrent": self._max_concurrent,
            "total_agents": len(self._tasks),
            "queued_follow_ups": len(self.followups.records),
            "state_counts": state_counts,
            "scheduler": scheduler,
            "provider_scheduler": provider_limiter.get_provider_scheduler().stats(),
            "metrics": self.metrics.snapshot(),
            "semaphore_value": scheduler["available"],
        }


def get_executor(core: Any = None, *, create: bool = True) -> AgentExecutor | None:
    """Get the active root's executor, never one from another core.

    The no-argument form is retained only for explicitly injected services
    inside a RuntimeServices scope.
    """
    if core is None:
        from penguin.core_runtime.isolation import scoped_service

        return scoped_service("agent_executor", lambda: None)

    from penguin.multi.controller import agent_tree_for

    tree = agent_tree_for(core, create=create, recover=True)
    return tree.executor if tree is not None else None


def set_executor(executor: AgentExecutor) -> None:
    """Inject a custom executor into its owning root for compatibility."""
    from penguin.core_runtime.isolation import set_scoped_service
    from penguin.multi.controller import agent_tree_for

    tree = agent_tree_for(executor._core)
    if tree is None:
        raise ValueError("Executor must have a core")
    tree.attach(executor)
    set_scoped_service("agent_executor", executor)
