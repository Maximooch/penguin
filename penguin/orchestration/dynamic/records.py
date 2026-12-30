"""Durable audit records. Child prompts and provider payloads stay off events."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field

from .artifacts import FindingDecision, Report, WorkflowArtifact
from .schema import Identifier, StepID, StrictModel, WorkflowPlan, utcnow

__all__ = [
    "Approval",
    "StepResult",
    "WorkflowSnapshot",
    "WorkflowStepRun",
    "new_workflow",
]


class Approval(StrictModel):
    """The precise plan and operator that granted this execution."""

    digest: str
    approved_by: str
    approved_at: datetime


class WorkflowStepRun(StrictModel):
    """An attempt has its own identity before the child is admitted."""

    run_id: Identifier = Field(default_factory=lambda: f"wfr_{uuid4().hex}")
    agent_id: Identifier = Field(default_factory=lambda: f"audit_{uuid4().hex[:20]}")
    step_id: StepID
    attempt: int = Field(default=1, ge=1, le=3)
    status: Literal[
        "pending",
        "ready",
        "running",
        "completed",
        "waiting_input",
        "interrupted",
        "cancelled",
        "failed",
        "timed_out",
    ] = "pending"
    child_task_id: Identifier | None = None
    session_id: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    reason: str | None = None
    charged_tokens: int = Field(default=0, ge=0)
    reported_tokens: int | None = Field(default=None, ge=0)
    artifact_id: Identifier | None = None


class WorkflowSnapshot(StrictModel):
    """A recoverable workflow plus bounded structured evidence."""

    plan: WorkflowPlan
    status: Literal[
        "awaiting_approval",
        "running",
        "pausing",
        "paused",
        "cancelling",
        "cancelled",
        "interrupted",
        "failing",
        "failed",
        "timing_out",
        "timed_out",
        "waiting_input",
        "completed",
    ] = "awaiting_approval"
    approval: Approval | None = None
    deadline: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)
    reason: str | None = None
    runs: tuple[WorkflowStepRun, ...] = Field(min_length=1, max_length=20)
    artifacts: tuple[WorkflowArtifact, ...] = Field(default=(), max_length=20)
    decisions: tuple[FindingDecision, ...] = ()
    report: Report | None = None
    feedback: tuple[str, ...] = Field(default=(), max_length=8)

    @property
    def current(self) -> dict[str, WorkflowStepRun]:
        return {run.step_id: run for run in self.runs}

    @property
    def active(self) -> tuple[WorkflowStepRun, ...]:
        return tuple(run for run in self.runs if run.status == "running")

    @property
    def terminal(self) -> bool:
        return self.status in ("cancelled", "failed", "timed_out", "completed")

    @property
    def charged_tokens(self) -> int:
        return sum(run.charged_tokens for run in self.runs)

    def inputs(self, step_id: str) -> tuple[WorkflowArtifact, ...]:
        """Follow only edges explicitly reviewed in the plan."""
        dependencies = self.plan.by_id[step_id].depends_on
        produced = {artifact.step_id: artifact for artifact in self.artifacts}
        return tuple(produced[step] for step in dependencies)

    def public(self, *, detail: bool = True) -> dict[str, Any]:
        """Return an owner-scoped projection without raw child replies or prompts."""
        data: dict[str, Any] = {
            "workflow_id": self.plan.workflow_id,
            "plan_digest": self.plan.digest,
            "status": self.status,
            "reason": self.reason,
            "objective": self.plan.objective,
            "project_id": self.plan.project_id,
            "task_id": self.plan.task_id,
            "source_session_id": self.plan.source_session_id,
            "approved": self.approval is not None,
            "updated_at": self.updated_at.isoformat(),
            "deadline": self.deadline.isoformat() if self.deadline else None,
            "budget": self.plan.budget.model_dump(),
            "charged_tokens": self.charged_tokens,
            "steps": {key: run.status for key, run in self.current.items()},
        }
        if detail:
            data.update(
                runs=[run.model_dump(mode="json") for run in self.runs],
                artifacts=[result.index() for result in self.artifacts],
                report=self.report.model_dump(mode="json") if self.report else None,
            )
        return data


@dataclass(frozen=True)
class StepResult:
    """Transport result consumed once by the durable state machine."""

    status: Literal[
        "completed", "waiting_input", "failed", "timed_out", "cancelled", "interrupted"
    ]
    text: str = ""
    reported_tokens: int | None = None
    retryable: bool = False


def new_workflow(plan: WorkflowPlan) -> WorkflowSnapshot:
    """Capture the pending graph without reserving or starting any child."""
    return WorkflowSnapshot(
        plan=plan,
        updated_at=plan.created_at,
        runs=tuple(WorkflowStepRun(step_id=spec.step_id) for spec in plan.steps),
    )
