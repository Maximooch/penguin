"""Deterministic graph, budget and independent verification requirements."""

from __future__ import annotations

from collections import Counter
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING

from .schema import WorkflowBudget, WorkflowError, WorkflowPlan

if TYPE_CHECKING:
    from .schema import AuditRequest, DynamicLimits, WorkflowProposal, WorkflowStepSpec

__all__ = ["build_plan", "check_budget", "validate_plan"]


def check_budget(budget: WorkflowBudget, limits: DynamicLimits) -> None:
    """Check operator-configured caps before even calling the planner."""
    if not limits.enabled:
        raise WorkflowError("Dynamic audits are disabled")
    for field in WorkflowBudget.model_fields:
        if getattr(budget, field) > getattr(limits, field):
            raise WorkflowError(f"Workflow exceeds configured {field}")


def _quorum(steps: tuple[WorkflowStepSpec, ...], limits: DynamicLimits) -> int:
    attempts = sum(step.max_attempts for step in steps)
    return limits.high_risk_requires_reviewers if attempts > 5 else 1


def validate_plan(plan: WorkflowPlan, limits: DynamicLimits) -> None:
    """Reject unsupported work, unreachable steps, invalid links or weakened checks."""
    check_budget(plan.budget, limits)
    if len(plan.by_id) != len(plan.steps):
        raise WorkflowError("Duplicate workflow step ID")
    if sum(step.max_attempts for step in plan.steps) > plan.budget.max_agents:
        raise WorkflowError("Agent attempts exceed the plan budget")
    if (
        sum(step.max_attempts * step.token_budget for step in plan.steps)
        > plan.budget.max_total_tokens
    ):
        raise WorkflowError("Step token reservations exceed the plan budget")
    if any(
        step.timeout_seconds > plan.budget.max_wall_clock_seconds for step in plan.steps
    ):
        raise WorkflowError("Step timeout exceeds the workflow deadline")
    if plan.reviewers_required < _quorum(plan.steps, limits):
        raise WorkflowError("The review quorum is below the operator policy")
    specs = plan.by_id
    graph = {step.step_id: set(step.depends_on) for step in plan.steps}
    if any(deps.difference(specs) for deps in graph.values()):
        raise WorkflowError("Unknown workflow dependency")
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise WorkflowError("Workflow dependencies contain a cycle") from exc
    finals = [key for key, step in specs.items() if step.kind == "synthesize"]
    if len(finals) != 1:
        raise WorkflowError("Exactly one synthesis step is required")
    findings = {key for key, step in specs.items() if step.kind == "explore"}
    checks = {key for key, step in specs.items() if step.kind in ("review", "refute")}
    if not findings or not checks:
        raise WorkflowError(
            "A discovery step and independent verification are required"
        )
    if graph[finals[0]] != checks:
        raise WorkflowError("Synthesis must depend on all and only the verifiers")
    counts: Counter[str] = Counter()
    for key in checks:
        if not graph[key] or not graph[key] <= findings:
            raise WorkflowError("Reviewers must consume one or more discovery batches")
        counts.update(graph[key])
    for key in findings:
        if not graph[key] <= findings:
            raise WorkflowError("Discovery can depend only on earlier discovery")
        if counts[key] < plan.reviewers_required:
            raise WorkflowError("Unreachable discovery or insufficient review quorum")


def build_plan(
    request: AuditRequest,
    proposal: WorkflowProposal,
    limits: DynamicLimits,
    *,
    actor: str,
    scope_fingerprint: str,
) -> WorkflowPlan:
    """Attach identity and enforcement policy outside the model's control."""
    reviewers = _quorum(proposal.steps, limits)
    plan = WorkflowPlan(
        **request.model_dump(),
        created_by=actor,
        scope_fingerprint=scope_fingerprint,
        steps=proposal.steps,
        risk_level="high" if reviewers > 1 else "low",
        reviewers_required=reviewers,
    )
    validate_plan(plan, limits)
    return plan
