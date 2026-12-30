"""Worker-bound ITUV activities. Workflow inputs never supply runtime objects."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

try:
    from temporalio import activity
except ImportError:
    activity = None

__all__ = ["PhaseInput", "PhaseOutput", "WorkflowActivities"]
logger = logging.getLogger(__name__)


def _activity(fn):
    return activity.defn(fn) if activity is not None else fn


@dataclass
class PhaseInput:
    """Small, replayable input. Only evidence from completed phases is forwarded."""

    workflow_id: str
    task_id: str
    blueprint_id: str | None
    context_snapshot_id: str | None
    config: dict[str, Any]
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    cancelled: bool = False


@dataclass
class PhaseOutput:
    """Serializable result containing counts and status, without raw tool output."""

    success: bool
    artifacts: dict[str, Any]
    context_snapshot_id: str | None
    error_message: str | None = None


class WorkflowActivities:
    """Register one activity set per worker. The runtime stays outside replay."""

    def __init__(self, core: Any):
        self.core = core

    def registered(self) -> list[Any]:
        """Return the bound activity definitions for Temporal."""
        return [
            self.implement_activity,
            self.test_activity,
            self.use_activity,
            self.verify_activity,
            self.submit_activity,
            self.release_activity,
        ]

    async def _execute(self, name: str, request: PhaseInput) -> PhaseOutput:
        from penguin.orchestration.backend import WorkflowPhase
        from penguin.orchestration.phases import ITUVRunner
        from penguin.project.exceptions import ValidationError

        runner = None
        claimed = False
        operator_seconds = None
        try:
            if activity is not None and activity.in_activity():
                info = activity.info()
                if info.workflow_id != request.workflow_id:
                    raise ValidationError("Workflow identity mismatch")
                # Use the broker's activity timeout, never a task's input payload.
                if info.start_to_close_timeout is not None:
                    operator_seconds = int(info.start_to_close_timeout.total_seconds())
            runner = ITUVRunner.from_core(
                self.core, request.task_id, request.workflow_id
            )
            if name == "release":
                await runner.release(failed=not request.cancelled)
                artifacts = {}
            elif name == "submit":
                await runner.submit(request.evidence)
                artifacts = {"review_submitted": True}
            else:
                if name == "implement":
                    await runner.claim()
                    claimed = True
                artifacts = await runner.execute(
                    WorkflowPhase(name),
                    request.evidence,
                    operator_seconds=operator_seconds,
                )
            return PhaseOutput(True, artifacts, request.context_snapshot_id)
        except asyncio.CancelledError:
            if runner and claimed:
                await runner.release(failed=False)
            raise
        except (ValidationError, TimeoutError) as exc:
            message = (
                str(exc) if isinstance(exc, ValidationError) else "Phase timed out"
            )
        except Exception as exc:
            logger.exception("ITUV activity %s failed", name)
            message = f"{name} failed ({type(exc).__name__})"
        if runner and claimed:
            await runner.release(failed=True)
        return PhaseOutput(False, {}, request.context_snapshot_id, message)

    @_activity
    async def implement_activity(self, request: PhaseInput) -> PhaseOutput:
        """Claim the project task and run the worker's engine once."""
        return await self._execute("implement", request)

    @_activity
    async def test_activity(self, request: PhaseInput) -> PhaseOutput:
        """Require executed test cases and a clean exit."""
        return await self._execute("test", request)

    @_activity
    async def use_activity(self, request: PhaseInput) -> PhaseOutput:
        """Run declared usage steps with the worker's permissions."""
        return await self._execute("use", request)

    @_activity
    async def verify_activity(self, request: PhaseInput) -> PhaseOutput:
        """Validate prior phase evidence before the review commit point."""
        return await self._execute("verify", request)

    @_activity
    async def submit_activity(self, request: PhaseInput) -> PhaseOutput:
        """Commit the review submission exactly once."""
        return await self._execute("submit", request)

    @_activity
    async def release_activity(self, request: PhaseInput) -> PhaseOutput:
        """Release only the specified claim. Safe to call more than once."""
        return await self._execute("release", request)


# Stable callable names for imports and workflow scheduling. Calling an unbound
# activity without the worker fails before any task can be claimed.
(
    implement_activity,
    test_activity,
    use_activity,
    verify_activity,
    submit_activity,
    release_activity,
) = WorkflowActivities(None).registered()
