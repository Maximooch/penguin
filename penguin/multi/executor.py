"""Background agent execution for parallel multi-agent workflows.

This module provides the AgentExecutor class for running multiple agents
concurrently on one owning event loop.
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any
from uuid import uuid4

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


class AgentState(Enum):
    """State of an agent in the executor."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class AgentExecutionOutcome:
    """Normalized terminal state derived from an agent execution payload."""

    state: AgentState
    error: str | None = None


def classify_agent_result(result: Any) -> AgentExecutionOutcome:
    """Classify returned agent data without relying on exceptions alone."""

    if not isinstance(result, Mapping):
        return AgentExecutionOutcome(AgentState.COMPLETED)

    status = str(result.get("status", "")).strip().lower()
    if bool(result.get("aborted")) or status in {
        "aborted",
        "cancelled",
        "canceled",
    }:
        details = result.get("error") or result.get("message")
        return AgentExecutionOutcome(
            AgentState.CANCELLED,
            str(details) if details else "Child execution was aborted",
        )

    error = result.get("error")
    if error or status in {"error", "failed", "failure"}:
        details = error or result.get("message") or "Child execution failed"
        return AgentExecutionOutcome(AgentState.FAILED, str(details))

    return AgentExecutionOutcome(AgentState.COMPLETED)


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
    task_id: str = field(default_factory=lambda: uuid4().hex)
    ancestors: tuple[str, ...] = ()
    slot: ChildSlot | None = field(default=None, repr=False)
    raw_result: Any = None
    ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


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
        self._max_concurrent = self.scheduler.limit
        self._tasks: dict[str, AgentTask] = {}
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
        return sum(1 for t in self._tasks.values() if t.state == AgentState.PENDING)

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
            ValueError: If agent_id already exists
        """
        async with self._lock:
            record = self.prepare(agent_id, prompt, metadata)
            self.register(record)
            record.ready.set()
        return agent_id

    def prepare(
        self, agent_id: str, prompt: str, metadata: dict[str, Any] | None = None
    ) -> AgentTask:
        """Reserve an event-loop task privately before publishing any child state."""
        if self._closing:
            raise RuntimeError("Agent executor is shutting down")
        if agent_id in self._tasks:
            raise ValueError(f"Agent '{agent_id}' already exists")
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
        self._tasks[record.agent_id] = record

    def latest(self, agent_id: str) -> AgentTask | None:
        """Return the current or most recently settled turn for this child."""
        return self._tasks.get(agent_id)

    def discard(self, record: AgentTask) -> None:
        """Roll back an uncommitted admission without affecting another task."""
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

    async def _run_agent(self, agent_task: AgentTask) -> None:
        """Run a child only after both publication and scheduler admission.

        Args:
            agent_task: The AgentTask to execute
        """
        token = _CURRENT_AGENT_TASK.set(agent_task)
        try:
            await agent_task.ready.wait()
            agent_task.slot = ChildSlot(self.scheduler)
            async with agent_task.slot:
                agent_task.state = AgentState.RUNNING
                agent_task.started_at = time.time()
                logger.info(f"Agent '{agent_task.agent_id}' started execution")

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
                elif asyncio.iscoroutinefunction(
                    getattr(self._core, "send_to_agent", None)
                ):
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
                    result = "Core does not have process or chat method"

                outcome = classify_agent_result(result)
                agent_task.raw_result = result
                agent_task.result = str(result) if result else ""
                agent_task.state = outcome.state
                agent_task.error = outcome.error
                logger.info(
                    "Agent '%s' finished with state %s",
                    agent_task.agent_id,
                    outcome.state.value,
                )

        except asyncio.CancelledError:
            agent_task.state = AgentState.CANCELLED
            logger.info(f"Agent '{agent_task.agent_id}' was cancelled")
            raise

        except Exception as e:
            agent_task.error = str(e)
            agent_task.state = AgentState.FAILED
            logger.error(f"Agent '{agent_task.agent_id}' failed: {e}")
        finally:
            _CURRENT_AGENT_TASK.reset(token)
            agent_task.finished_at = time.time()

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
        async with slot.observe(bounded=timeout is not None) if slot else nullcontext():
            done, pending = await asyncio.wait(
                tasks,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED if first else asyncio.ALL_COMPLETED,
            )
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

        from penguin.multi.mailbox import AgentMailbox

        mailbox = getattr(getattr(self._core, "engine", None), "agent_mailbox", None)
        return {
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
            "messaging": mailbox.status(agent_id)
            if isinstance(mailbox, AgentMailbox)
            else None,
        }

    def get_all_status(self) -> dict[str, dict[str, Any]]:
        """Get status of all agents.

        Returns:
            Dict mapping agent_id to status dict
        """
        return {aid: self.get_status(aid) for aid in self._tasks}

    async def cancel(self, agent_id: str) -> bool:
        """Cancel a running agent.

        Args:
            agent_id: The agent to cancel

        Returns:
            True if cancelled, False if not found or already complete
        """
        agent_task = self._tasks.get(agent_id)
        if not agent_task or not agent_task.task:
            return False

        if agent_task.state in (
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
        ):
            return False

        agent_task.task.cancel()
        try:
            await agent_task.task
        except asyncio.CancelledError:
            pass
        # The agent may have reached its own outcome while the cancel was in
        # flight; that outcome stands.
        if agent_task.state in (AgentState.COMPLETED, AgentState.FAILED):
            return False
        agent_task.state = AgentState.CANCELLED
        return True

    async def cancel_all(self) -> int:
        """Cancel all running agents.

        Returns:
            Number of agents cancelled
        """
        cancelled = 0
        for agent_id in list(self._tasks.keys()):
            if await self.cancel(agent_id):
                cancelled += 1
        return cancelled

    async def shutdown(self) -> int:
        """Cancel and await every unfinished background agent.

        Returns:
            Number of tasks cancelled during shutdown.
        """

        self._closing = True
        cancelled = await self.cancel_all()
        unfinished = [
            agent_task.task
            for agent_task in self._tasks.values()
            if agent_task.task is not None and not agent_task.task.done()
        ]
        if unfinished:
            await asyncio.gather(*unfinished, return_exceptions=True)
        return cancelled

    def pause(self, agent_id: str) -> bool:
        """Pause an agent.

        This marks the task as paused; actual execution control depends on the
        agent implementation.

        Args:
            agent_id: The agent to pause

        Returns:
            True if marked as paused
        """
        agent_task = self._tasks.get(agent_id)
        if not agent_task or agent_task.state != AgentState.RUNNING:
            return False

        agent_task.state = AgentState.PAUSED
        return True

    def resume(self, agent_id: str) -> bool:
        """Resume a paused agent.

        Args:
            agent_id: The agent to resume

        Returns:
            True if marked as running
        """
        agent_task = self._tasks.get(agent_id)
        if not agent_task or agent_task.state != AgentState.PAUSED:
            return False

        agent_task.state = AgentState.RUNNING
        return True

    def cleanup(self, agent_id: str) -> bool:
        """Remove a completed agent from tracking.

        Args:
            agent_id: The agent to remove

        Returns:
            True if removed
        """
        if agent_id in self._tasks:
            agent_task = self._tasks[agent_id]
            if agent_task.state in (
                AgentState.COMPLETED,
                AgentState.FAILED,
                AgentState.CANCELLED,
            ):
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
            "state_counts": state_counts,
            "scheduler": scheduler,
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

    tree = agent_tree_for(core, create=create)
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
