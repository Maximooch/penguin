"""Deterministic ITUV orchestration. Only activities touch the project runtime."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from .activities import (
    PhaseInput,
    PhaseOutput,
    implement_activity,
    release_activity,
    submit_activity,
    test_activity,
    use_activity,
    verify_activity,
)

try:
    from temporalio import workflow
    from temporalio.common import RetryPolicy
except ImportError:
    workflow = None

__all__ = ["ITUVWorkflow", "ITUVWorkflowInput", "ITUVWorkflowResult", "WorkflowPhase"]


def _decorator(name: str):
    return getattr(workflow, name) if workflow is not None else lambda fn: fn


class WorkflowPhase(str, Enum):
    """Recorded phase identifiers retained for existing clients."""

    PENDING = "pending"
    IMPLEMENT = "implement"
    TEST = "test"
    USE = "use"
    VERIFY = "verify"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"


@dataclass
class ITUVWorkflowInput:
    """Project identifiers and operator limits."""

    task_id: str
    blueprint_id: str | None = None
    config: dict[str, Any] | None = None


@dataclass
class ITUVWorkflowResult:
    """Final workflow outcome and compact review evidence."""

    success: bool
    phase: WorkflowPhase
    phase_results: list[dict[str, Any]]
    artifacts: dict[str, Any]
    error_message: str | None = None


@_decorator("defn")
class ITUVWorkflow:
    """Run a single claim to review or settle it on failure or cancellation."""

    def __init__(self):
        self._phase = WorkflowPhase.PENDING
        self._paused = False
        self._cancelled = False
        self._settling = False
        self._feedback: dict[str, Any] | None = None
        self._phase_results: list[dict[str, Any]] = []
        self._artifacts: dict[str, Any] = {}
        self._progress = 0
        self._error_message: str | None = None

    def _now(self) -> str:
        if workflow is None:
            return datetime.utcnow().isoformat()
        return workflow.now().replace(tzinfo=None).isoformat()

    def _id(self) -> str:
        if workflow is None:
            return "unbound"
        return workflow.info().workflow_id

    async def _checkpoint(self) -> bool:
        if self._paused and workflow is not None:
            await workflow.wait_condition(lambda: not self._paused or self._cancelled)
        return not self._cancelled and not self._paused

    async def _invoke(self, fn: Any, request: PhaseInput, seconds: int) -> PhaseOutput:
        if workflow is None:
            return await fn(request)
        # A missed completion may hide a successful external side effect.
        # Only claim release is idempotent and safe to retry automatically.
        attempts = 3 if fn is release_activity else 1
        return await workflow.execute_activity(
            fn,
            request,
            start_to_close_timeout=timedelta(seconds=seconds),
            retry_policy=RetryPolicy(maximum_attempts=attempts),
        )

    def _result(
        self, phase: WorkflowPhase, error: str | None = None
    ) -> ITUVWorkflowResult:
        self._settling = True
        self._phase = phase
        self._paused = False
        self._error_message = error
        return ITUVWorkflowResult(
            phase == WorkflowPhase.COMPLETED,
            phase,
            self._phase_results,
            self._artifacts,
            error,
        )

    @_decorator("run")
    async def run(self, input: ITUVWorkflowInput) -> ITUVWorkflowResult:
        """Execute four phases and submit for human review only after all pass."""
        limits = (input.config or {}).get("phase_timeouts") or {}
        phases = (
            (WorkflowPhase.IMPLEMENT, implement_activity, 600),
            (WorkflowPhase.TEST, test_activity, 300),
            (WorkflowPhase.USE, use_activity, 180),
            (WorkflowPhase.VERIFY, verify_activity, 120),
        )
        workflow_id = self._id()

        def request() -> PhaseInput:
            return PhaseInput(
                workflow_id,
                input.task_id,
                input.blueprint_id,
                None,
                {},
                evidence=dict(self._artifacts),
                cancelled=self._cancelled,
            )

        attempted = False
        try:
            for i, (phase, fn, default_seconds) in enumerate(phases):
                if not await self._checkpoint():
                    break
                self._phase = phase
                started = self._now()
                attempted = True
                result = await self._invoke(
                    fn, request(), limits.get(phase.value, default_seconds)
                )
                self._phase_results.append(
                    {
                        "phase": phase.value,
                        "started_at": started,
                        "completed_at": self._now(),
                        "success": result.success,
                        "artifacts": result.artifacts,
                        "error_message": result.error_message,
                    }
                )
                if result.success is not True:
                    self._error_message = (
                        result.error_message or f"{phase.value} failed"
                    )
                    break
                self._artifacts[phase.value] = result.artifacts
                self._progress = min(99, (i + 1) * 100 // len(phases))
            else:
                if await self._checkpoint():
                    self._settling = True
                    submission = await self._invoke(submit_activity, request(), 60)
                    if (
                        submission.success is True
                        and submission.artifacts.get("review_submitted") is True
                    ):
                        self._progress = 100
                        return self._result(WorkflowPhase.COMPLETED)
                    self._error_message = (
                        submission.error_message or "Review submission failed"
                    )
        except asyncio.CancelledError:
            self._cancelled = True
            raise
        except Exception as exc:
            self._error_message = (
                f"{self._phase.value} activity failed ({type(exc).__name__})"
            )
        finally:
            self._settling = True
            if attempted and self._phase != WorkflowPhase.COMPLETED:
                try:
                    release = await self._invoke(release_activity, request(), 30)
                    if release.success is not True:
                        self._error_message = "Claim release could not be confirmed"
                except Exception as exc:
                    self._error_message = f"Claim release failed ({type(exc).__name__})"

        if self._cancelled:
            return self._result(
                WorkflowPhase.CANCELLED, self._error_message or "Workflow cancelled"
            )
        return self._result(
            WorkflowPhase.FAILED, self._error_message or "Workflow did not complete"
        )

    @_decorator("signal")
    async def pause(self) -> None:
        """Hold the next phase without replacing its current identity."""
        if not self._settling and not self._cancelled:
            self._paused = True

    @_decorator("signal")
    async def resume(self) -> None:
        """Continue a paused workflow."""
        if not self._settling:
            self._paused = False

    @_decorator("signal")
    async def cancel(self) -> None:
        """Cancel at a phase boundary before submission."""
        if not self._settling:
            self._cancelled = True
            self._paused = False

    @_decorator("signal")
    async def inject_feedback(self, feedback: dict[str, Any]) -> None:
        """Retain feedback separately from the worker command and evidence."""
        if not self._settling:
            self._feedback = feedback

    @_decorator("query")
    def get_status(self) -> dict[str, Any]:
        """Return execution state for the client projection."""
        return {
            "phase": self._phase.value,
            "paused": self._paused,
            "cancelled": self._cancelled,
            "progress": self._progress,
            "error_message": self._error_message,
        }

    @_decorator("query")
    def get_progress(self) -> int:
        """Return the committed percentage."""
        return self._progress

    @_decorator("query")
    def get_artifacts(self) -> dict[str, Any]:
        """Return passing phase evidence."""
        return self._artifacts

    @_decorator("query")
    def get_phase_results(self) -> list[dict[str, Any]]:
        """Return completed phase results, including failures."""
        return self._phase_results
