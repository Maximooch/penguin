"""Strict, bounded inputs and immutable approval targets for dynamic audits."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Annotated, Literal, Self, TypeVar
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from penguin.system.session_paths import is_session_id

__all__ = [
    "AuditRequest",
    "DynamicLimits",
    "Identifier",
    "StepID",
    "StrictModel",
    "WorkflowBudget",
    "WorkflowError",
    "WorkflowPlan",
    "WorkflowProposal",
    "WorkflowStepSpec",
    "read_json",
    "utcnow",
]

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
StepID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
_T = TypeVar("_T", bound=BaseModel)


def utcnow() -> datetime:
    """Use a timezone-aware server timestamp for every durable transition."""
    return datetime.now(timezone.utc)


class WorkflowError(ValueError):
    """A safe, public constraint or workflow lifecycle error."""


class StrictModel(BaseModel):
    """Plans cannot silently admit extra model instructions or coerced values."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise WorkflowError("Duplicate JSON field")
    return result


def read_json(schema: type[_T], raw: str, *, limit: int = 65_536) -> _T:
    """Reject duplicate keys, prose, malformed payloads and unbounded handoffs."""
    if not isinstance(raw, str):
        raise WorkflowError("Expected a JSON object")
    try:
        if len(raw.encode()) > limit:
            raise WorkflowError("JSON input exceeds its size limit")
        json.loads(raw, object_pairs_hook=_unique_object)
        return schema.model_validate_json(raw, strict=True)
    except ValidationError as exc:
        problem = exc.errors(include_input=False, include_url=False)[0]
        location = ".".join(map(str, problem["loc"]))[:96]
        # Unknown model fields can themselves be private or adversarial.
        if problem["type"] == "extra_forbidden":
            location = "unexpected field"
        raise WorkflowError(
            f"Invalid {schema.__name__} at {location or 'root'}"
        ) from exc
    except (json.JSONDecodeError, RecursionError, UnicodeError) as exc:
        raise WorkflowError("Expected a single valid JSON object") from exc


class WorkflowBudget(StrictModel):
    """Upper bounds include retries and every agent launched by the workflow."""

    max_agents: int = Field(default=8, ge=1, le=20)
    max_concurrent_agents: int = Field(default=3, ge=1, le=5)
    max_wall_clock_seconds: int = Field(default=900, ge=1, le=7200)
    max_total_tokens: int = Field(default=65_536, ge=1, le=2_000_000)

    @model_validator(mode="after")
    def validate_parallelism(self) -> Self:
        if self.max_concurrent_agents > self.max_agents:
            raise ValueError("Concurrent agents exceed total agent allowance")
        return self


class DynamicLimits(WorkflowBudget):
    """Operator settings. The initial surface supports explicit, approved audits."""

    enabled: bool = False
    require_approval: Literal[True] = True
    auto: Literal[False] = False
    max_agents: int = Field(default=20, ge=1, le=20)
    max_concurrent_agents: int = Field(default=5, ge=1, le=5)
    max_wall_clock_seconds: int = Field(default=7200, ge=1, le=7200)
    max_total_tokens: int = Field(default=2_000_000, ge=1, le=2_000_000)
    high_risk_requires_reviewers: int = Field(default=2, ge=2, le=5)


class AuditRequest(StrictModel):
    """The caller owns the objective and limits. The model proposes steps."""

    objective: str = Field(min_length=1, max_length=4096, pattern=r"\S")
    source_session_id: str
    project_id: Identifier
    task_id: Identifier | None = None
    budget: WorkflowBudget = Field(default_factory=WorkflowBudget)

    @field_validator("source_session_id")
    @classmethod
    def safe_session(cls, value: str) -> str:
        if not is_session_id(value):
            raise ValueError("Invalid source session")
        return value


class WorkflowStepSpec(StrictModel):
    """A read-only audit step with explicit input and output bounds."""

    step_id: StepID
    kind: Literal["explore", "review", "refute", "synthesize"]
    title: str = Field(min_length=1, max_length=128, pattern=r"\S")
    prompt: str = Field(min_length=1, max_length=4096, pattern=r"\S")
    depends_on: tuple[StepID, ...] = Field(default=(), max_length=19)
    allowed_tools: tuple[Literal["read_file", "list_files"], ...] = Field(
        default=(), max_length=2
    )
    max_attempts: int = Field(default=1, ge=1, le=3)
    timeout_seconds: int = Field(default=120, ge=1, le=1800)
    token_budget: int = Field(default=8192, ge=512, le=200_000)
    mutation_policy: Literal["read_only"] = "read_only"

    @model_validator(mode="after")
    def validate_lists(self) -> Self:
        for items in (self.depends_on, self.allowed_tools):
            if len(set(items)) != len(items):
                raise ValueError("Duplicate tools or dependency IDs")
        if self.kind == "synthesize" and self.allowed_tools:
            raise ValueError("Synthesis must use verified artifacts only")
        return self


class WorkflowProposal(StrictModel):
    """The entire output grammar of the model-backed planner."""

    steps: tuple[WorkflowStepSpec, ...] = Field(min_length=3, max_length=20)


class WorkflowPlan(AuditRequest):
    """A server-owned, immutable plan bound to its reviewed scope and runtime."""

    workflow_id: str = Field(
        default_factory=lambda: f"dyn_{uuid4().hex}", pattern=r"^dyn_[0-9a-f]{32}$"
    )
    created_at: datetime = Field(default_factory=utcnow)
    created_by: str = Field(min_length=1, max_length=256)
    mode: Literal["explicit"] = "explicit"
    risk_level: Literal["low", "high"]
    reviewers_required: int = Field(ge=1, le=5)
    scope_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    steps: tuple[WorkflowStepSpec, ...] = Field(min_length=3, max_length=20)

    @property
    def digest(self) -> str:
        """Bind approval to the complete proposal, not a mutable workflow ID."""
        data = self.model_dump_json()
        return hashlib.sha256(data.encode()).hexdigest()

    @property
    def by_id(self) -> dict[str, WorkflowStepSpec]:
        """Look up immutable specs by their checked local IDs."""
        return {step.step_id: step for step in self.steps}

    def preview(self) -> dict[str, object]:
        """Show exactly what the operator would authorize before any child runs."""
        return {
            "workflow_id": self.workflow_id,
            "plan_digest": self.digest,
            "approval_required": True,
            "risk_level": self.risk_level,
            "reviewers_required": self.reviewers_required,
            "max_dispatches": sum(step.max_attempts for step in self.steps),
            "tools": sorted(
                {tool for step in self.steps for tool in step.allowed_tools}
            ),
            "budget": self.budget.model_dump(),
            "steps": [step.model_dump(mode="json") for step in self.steps],
            "objective": self.objective,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "source_session_id": self.source_session_id,
        }
