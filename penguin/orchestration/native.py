"""In-process ITUV workflows with durable state and review-owned completion."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from penguin.project.exceptions import ValidationError
from penguin.project.models import TaskStatus

from .backend import (
    OrchestrationBackend,
    PhaseResult,
    WorkflowInfo,
    WorkflowPhase,
    WorkflowResult,
    WorkflowStatus,
)
from .native_owner import native_owner, owner_has_exited
from .phases import PHASES, ITUVRunner
from .state import WorkflowState, WorkflowStateStorage

if TYPE_CHECKING:
    from pathlib import Path

    from .config import OrchestrationConfig

__all__ = ["NativeBackend"]

logger = logging.getLogger(__name__)
_TERMINAL_STATUSES = frozenset(
    {WorkflowStatus.COMPLETED, WorkflowStatus.FAILED, WorkflowStatus.CANCELLED}
)


class NativeBackend(OrchestrationBackend):
    """Execute phases in order. Pause between phases and never replay lost work."""

    def __init__(self, config: OrchestrationConfig, storage_path: Path):
        self.config = config
        self.storage = WorkflowStateStorage(storage_path)
        self._active_workflows: dict[str, asyncio.Task[None]] = {}
        self._gates: dict[str, asyncio.Event] = {}
        self._paused_workflows: set[str] = set()
        self._cancelled_workflows: set[str] = set()
        self._finishing: set[str] = set()
        self._feedback_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._core: Any = None

    def set_core(self, core: Any) -> None:
        """Bind future starts and reconcile abandoned local claims on attachment."""
        if core is self._core:
            return
        self._core = core
        manager = getattr(core, "project_manager", None)
        if manager is None:
            return
        for state in self.storage.list_states(
            status_filter=[WorkflowStatus.RUNNING, WorkflowStatus.PAUSED], limit=-1
        ):
            if not owner_has_exited(state.config.get("native_owner")):
                continue
            task = manager.get_task(state.task_id)
            # A crash after the project commit must not undo a submitted result.
            if (
                task
                and task.status in (TaskStatus.PENDING_REVIEW, TaskStatus.COMPLETED)
                and any(
                    entry.to_state == TaskStatus.RUNNING
                    and entry.user_id == state.workflow_id
                    for entry in task.transition_history[-3:]
                )
            ):
                state.status = WorkflowStatus.COMPLETED
                state.phase = WorkflowPhase.COMPLETED
                state.progress = 100
            else:
                manager.release_task_claim(
                    state.task_id, state.workflow_id, reason="Native owner exited"
                )
                state.status = WorkflowStatus.FAILED
                state.error_message = "Native workflow interrupted by owner exit"
            state.updated_at = state.completed_at = datetime.utcnow()
            self.storage.save_state(state)

    async def start_workflow(
        self,
        task_id: str,
        blueprint_id: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> str:
        """Persist a run before dispatching it on the current event loop."""
        workflow_id = f"ituv-{task_id}-{uuid.uuid4().hex}"
        now = datetime.utcnow()
        core = self._core
        manager = getattr(core, "project_manager", None)
        task = manager.get_task(task_id) if manager is not None else None
        state = WorkflowState(
            workflow_id=workflow_id,
            task_id=task_id,
            blueprint_id=blueprint_id,
            project_id=getattr(task, "project_id", None),
            status=WorkflowStatus.RUNNING,
            phase=WorkflowPhase.IMPLEMENT,
            started_at=now,
            updated_at=now,
            config={"native_owner": native_owner()},
        )
        self.storage.save_state(state)
        self._gates[workflow_id] = asyncio.Event()
        self._gates[workflow_id].set()
        self._feedback_queues[workflow_id] = asyncio.Queue()
        execution = asyncio.create_task(self._run_workflow(state, core))
        self._active_workflows[workflow_id] = execution
        # A task cancelled before its first instruction never reaches finally.
        execution.add_done_callback(lambda done: self._forget(workflow_id, done))
        return workflow_id

    def _forget(self, workflow_id: str, done: asyncio.Task[None]) -> None:
        if self._active_workflows.get(workflow_id) is not done:
            return
        self._active_workflows.pop(workflow_id)
        self._feedback_queues.pop(workflow_id, None)
        self._gates.pop(workflow_id, None)
        self._paused_workflows.discard(workflow_id)
        self._cancelled_workflows.discard(workflow_id)
        self._finishing.discard(workflow_id)
        if not done.cancelled() and (error := done.exception()) is not None:
            logger.error(
                "Could not persist workflow outcome for %s", workflow_id, exc_info=error
            )

    async def get_workflow_status(self, workflow_id: str) -> WorkflowInfo | None:
        """Read the durable workflow status."""
        state = self.storage.get_state(workflow_id)
        return state.to_info() if state else None

    async def get_workflow_result(self, workflow_id: str) -> WorkflowResult | None:
        """Return evidence only for a terminal workflow."""
        state = self.storage.get_state(workflow_id)
        if not state or state.status not in _TERMINAL_STATUSES:
            return None
        duration = 0.0
        if state.started_at and state.completed_at:
            duration = (state.completed_at - state.started_at).total_seconds()
        return WorkflowResult(
            workflow_id=workflow_id,
            task_id=state.task_id,
            status=state.status,
            phase_results=state.phase_results,
            total_duration_sec=duration,
            artifacts=state.artifacts,
            error_message=state.error_message,
        )

    async def signal_workflow(
        self, workflow_id: str, signal: str, payload: dict[str, Any] | None = None
    ) -> bool:
        """Apply a signal once and preserve terminal outcomes."""
        state = self.storage.get_state(workflow_id)
        if (
            not state
            or state.status in _TERMINAL_STATUSES
            or workflow_id in self._finishing
        ):
            return False
        gate = self._gates.get(workflow_id)
        if gate is None and ("native_owner" in state.config or signal != "cancel"):
            # A different live process owns this run. Its asyncio task is not ours.
            return False
        if signal == "inject_feedback":
            self._feedback_queues[workflow_id].put_nowait(payload or {})
            return True
        if signal == "pause" and gate:
            gate.clear()
            self._paused_workflows.add(workflow_id)
            state.status = WorkflowStatus.PAUSED
        elif signal == "resume" and gate:
            self._paused_workflows.discard(workflow_id)
            gate.set()
            state.status = WorkflowStatus.RUNNING
        elif signal == "cancel":
            state.status = WorkflowStatus.CANCELLED
            state.completed_at = datetime.utcnow()
            if execution := self._active_workflows.get(workflow_id):
                self._cancelled_workflows.add(workflow_id)
                execution.cancel()
        else:
            return False
        state.updated_at = datetime.utcnow()
        self.storage.save_state(state)
        return True

    async def query_workflow(self, workflow_id: str, query: str) -> Any:
        """Return one of the public projections without exposing worker metadata."""
        state = self.storage.get_state(workflow_id)
        if not state:
            return None
        return {
            "status": {
                "status": state.status.value,
                "phase": state.phase.value,
                "progress": state.progress,
            },
            "progress": state.progress,
            "artifacts": state.artifacts,
            "phase_results": [pr.to_dict() for pr in state.phase_results],
        }.get(query)

    async def cancel_workflow(self, workflow_id: str) -> bool:
        """Cancel an owned task and wait for its claim cleanup."""
        execution = self._active_workflows.get(workflow_id)
        accepted = await self.signal_workflow(workflow_id, "cancel")
        if accepted and execution and execution is not asyncio.current_task():
            await asyncio.gather(execution, return_exceptions=True)
        return accepted

    async def list_workflows(
        self,
        project_id: str | None = None,
        status_filter: list[WorkflowStatus] | None = None,
        limit: int = 100,
    ) -> list[WorkflowInfo]:
        """List workflow summaries."""
        return [
            s.to_info()
            for s in self.storage.list_states(project_id, status_filter, limit)
        ]

    async def cleanup_completed(self, older_than_days: int = 30) -> int:
        """Remove old terminal workflow records."""
        return self.storage.cleanup_old(older_than_days)

    async def _checkpoint(self, state: WorkflowState) -> None:
        """Wait on explicit resume, including a pause during the last phase."""
        workflow_id = state.workflow_id
        await self._gates[workflow_id].wait()
        if workflow_id in self._cancelled_workflows:
            raise asyncio.CancelledError
        state.status = WorkflowStatus.RUNNING

    async def _run_workflow(self, state: WorkflowState, core: Any) -> None:
        workflow_id = state.workflow_id
        runner: ITUVRunner | None = None
        claimed = False
        try:
            await self._checkpoint(state)
            runner = ITUVRunner.from_core(core, state.task_id, workflow_id)
            await runner.claim()
            claimed = True
            for i, phase in enumerate(PHASES):
                await self._checkpoint(state)
                state.phase = phase
                state.updated_at = datetime.utcnow()
                self.storage.save_state(state)
                result = await self._execute_phase(runner, state)
                if workflow_id in self._cancelled_workflows:
                    raise asyncio.CancelledError
                state.phase_results.append(result)
                if not result.success:
                    state.error_message = result.error_message
                    state.status = WorkflowStatus.FAILED
                    return
                state.artifacts[phase.value] = result.artifacts
                state.progress = min(99, (i + 1) * 100 // len(PHASES))
                state.updated_at = datetime.utcnow()
                if workflow_id in self._paused_workflows:
                    state.status = WorkflowStatus.PAUSED
                self.storage.save_state(state)

            await self._checkpoint(state)
            # Project submission is the commit point. Reject late control signals.
            self._finishing.add(workflow_id)
            await runner.submit(state.artifacts)
            state.phase = WorkflowPhase.COMPLETED
            state.progress = 100
            state.status = WorkflowStatus.COMPLETED
        except asyncio.CancelledError:
            state.status = WorkflowStatus.CANCELLED
            raise
        except ValidationError as exc:
            state.status = WorkflowStatus.FAILED
            state.error_message = str(exc)
        except Exception as exc:
            logger.exception("Workflow %s failed", workflow_id)
            state.status = WorkflowStatus.FAILED
            state.error_message = f"Workflow failed ({type(exc).__name__})"
        finally:
            self._finishing.add(workflow_id)
            try:
                if claimed and runner and state.status != WorkflowStatus.COMPLETED:
                    await runner.release(failed=state.status == WorkflowStatus.FAILED)
            finally:
                state.updated_at = state.completed_at = datetime.utcnow()
                self.storage.save_state(state)

    async def _execute_phase(
        self, runner: ITUVRunner, state: WorkflowState
    ) -> PhaseResult:
        started_at = datetime.utcnow()
        artifacts: dict[str, Any] = {}
        error: str | None = None
        # A timed-out implementation or recipe may have produced side effects.
        # Retrying it automatically could execute them twice.
        timeout = self.config.phase_timeouts.get(state.phase.value, 600)
        try:
            async with asyncio.timeout(timeout):
                artifacts = await runner.execute(state.phase, state.artifacts)
        except TimeoutError:
            error = f"{state.phase.value} timed out after {timeout}s"
        except ValidationError as exc:
            error = str(exc)
        except Exception as exc:
            logger.exception("Workflow phase %s failed", state.phase.value)
            error = f"{state.phase.value} failed ({type(exc).__name__})"
        return PhaseResult(
            phase=state.phase,
            success=error is None,
            started_at=started_at,
            completed_at=datetime.utcnow(),
            artifacts=artifacts,
            error_message=error,
        )
