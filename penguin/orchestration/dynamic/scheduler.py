"""Bounded, durable dispatch of explicitly approved read-only audit steps."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Protocol

from . import transitions
from .artifacts import step_prompt
from .records import StepResult
from .schema import WorkflowError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from .records import WorkflowSnapshot, WorkflowStepRun
    from .schema import WorkflowPlan
    from .store import WorkflowStore

__all__ = ["StepWorker", "WorkflowScheduler"]

logger = logging.getLogger(__name__)
_STOP = frozenset({"cancelling", "failing", "timing_out"})


class StepWorker(Protocol):
    """A child may run only after its durable binding succeeds."""

    async def execute(
        self,
        plan: WorkflowPlan,
        run: WorkflowStepRun,
        prompt: str,
        admitted: Callable[[str, str], Awaitable[None]],
    ) -> StepResult: ...


class WorkflowScheduler:
    """One execution lease, with no restart or unapproved background dispatch."""

    def __init__(
        self,
        store: WorkflowStore,
        worker: StepWorker,
        *,
        poll_seconds: float = 0.25,
    ) -> None:
        self.store = store
        self.worker = worker
        self.poll_seconds = poll_seconds

    async def _execute(
        self, state: WorkflowSnapshot, run: WorkflowStepRun, lease: str
    ) -> StepResult:
        plan = state.plan
        spec = plan.by_id[run.step_id]

        async def admitted(task_id: str, session_id: str) -> None:
            def bind(latest: WorkflowSnapshot, now: datetime) -> WorkflowSnapshot:
                return transitions.attach(
                    transitions.advance(latest, now),
                    run.run_id,
                    child_task_id=task_id,
                    session_id=session_id,
                )

            current = await asyncio.to_thread(
                self.store.update, plan.workflow_id, plan.created_by, lease, bind
            )
            if current.status in _STOP:
                raise WorkflowError("Stopped before child dispatch")

        try:
            prompt = step_prompt(
                kind=spec.kind,
                objective=plan.objective,
                instructions=spec.prompt,
                inputs=state.inputs(run.step_id),
                decisions=state.decisions,
                feedback=state.feedback,
            )
            async with asyncio.timeout(spec.timeout_seconds) as timeout:
                result = await self.worker.execute(plan, run, prompt, admitted)
            return StepResult("timed_out") if timeout.expired() else result
        except TimeoutError:
            return StepResult("timed_out")
        except WorkflowError:
            return StepResult("failed")
        except Exception as error:
            # A transport failure after dispatch is not permission to replay.
            logger.error(
                "Workflow worker failed run_id=%s cause=%s",
                run.run_id,
                type(error).__name__,
            )
            return StepResult("interrupted")

    async def run(self, approved: WorkflowSnapshot, lease: str) -> WorkflowSnapshot:
        """Run one acquisition, draining every owned attempt before returning."""
        if approved.terminal:
            return approved
        if not approved.approval or not approved.deadline or approved.active:
            raise WorkflowError("Expected a freshly acquired approved plan")
        loop = asyncio.get_running_loop()
        plan = approved.plan
        key = plan.workflow_id, plan.created_by, lease
        # A backwards wall-clock correction cannot add time to an active worker.
        remaining = (approved.deadline - self.store.clock()).total_seconds()
        end = loop.time() + min(plan.budget.max_wall_clock_seconds, remaining)
        work: dict[str, asyncio.Task[StepResult]] = {}

        async def update(
            transition: Callable[[WorkflowSnapshot, datetime], WorkflowSnapshot],
        ) -> WorkflowSnapshot:
            def apply(state: WorkflowSnapshot, now: datetime) -> WorkflowSnapshot:
                if loop.time() >= end:
                    now = max(now, approved.deadline)
                return transition(state, now)

            return await asyncio.to_thread(self.store.update, *key, apply)

        state = approved
        try:
            while True:
                while (
                    state.status == "running"
                    and len(work) < plan.budget.max_concurrent_agents
                    and any(run.status == "ready" for run in state.current.values())
                ):
                    state = await update(transitions.claim_step)
                    fresh = [run for run in state.active if run.run_id not in work]
                    if not fresh:
                        break
                    [attempt] = fresh
                    work[attempt.run_id] = asyncio.create_task(
                        self._execute(state, attempt, lease),
                        name=f"workflow-step-{attempt.run_id}",
                    )
                if not work:
                    if state.active or state.status == "running":
                        raise WorkflowError("Workflow could not advance safely")
                    return state
                if state.status in _STOP:
                    for task in work.values():
                        if not task.done() and not task.cancelling():
                            task.cancel()
                done, _ = await asyncio.wait(
                    work.values(),
                    timeout=self.poll_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    status = await asyncio.to_thread(self.store.execution_status, *key)
                    if (
                        state.status != status
                        or self.store.clock() >= approved.deadline
                        or loop.time() >= end
                    ):
                        state = await update(transitions.advance)
                    continue
                for run_id, task in list(work.items()):
                    if task not in done:
                        continue
                    del work[run_id]
                    result = (
                        StepResult("cancelled") if task.cancelled() else task.result()
                    )

                    def settle(
                        current: WorkflowSnapshot,
                        now: datetime,
                        attempt_id: str = run_id,
                        outcome: StepResult = result,
                    ) -> WorkflowSnapshot:
                        return transitions.finish_step(
                            current, now, attempt_id, outcome
                        )

                    state = await update(settle)
        except WorkflowError:
            # A signal can immediately pause or cancel an idle newly acquired
            # lease before its first claim. No execution is needed in that case.
            current = await asyncio.to_thread(self.store.get, *key[:2])
            if not current.active and current.status != "running":
                return current
            raise
        finally:
            if work:
                for task in work.values():
                    if not task.done() and not task.cancelling():
                        task.cancel()
                await asyncio.gather(*work.values(), return_exceptions=True)
            if state.active or state.status == "running":
                try:
                    await update(transitions.interrupt)
                except WorkflowError:
                    # A successful signal or dead-owner recovery retired this lease.
                    logger.debug("Workflow lease retired workflow_id=%s", key[0])
