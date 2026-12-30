"""Deterministic admission and termination rules for approved audit DAGs."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from penguin.system.session_paths import is_session_id

from .artifacts import build_report, decide, parse_artifact
from .records import Approval, StepResult, WorkflowSnapshot, WorkflowStepRun
from .schema import WorkflowError

__all__ = [
    "activate",
    "advance",
    "attach",
    "claim_step",
    "finish_step",
    "interrupt",
    "signal",
]


def _update(state: WorkflowSnapshot, **values: Any) -> WorkflowSnapshot:
    return state.model_copy(update=values)


def _replace(state: WorkflowSnapshot, run: WorkflowStepRun) -> WorkflowSnapshot:
    return _update(
        state,
        runs=tuple(
            run if current.run_id == run.run_id else current for current in state.runs
        ),
    )


def _retry(state: WorkflowSnapshot, run: WorkflowStepRun) -> WorkflowSnapshot:
    if run.attempt >= state.plan.by_id[run.step_id].max_attempts:
        raise WorkflowError("No authorized attempts remain for this step")
    retry = WorkflowStepRun(step_id=run.step_id, attempt=run.attempt + 1)
    return _update(state, runs=(*state.runs, retry))


def activate(
    state: WorkflowSnapshot,
    now: datetime,
    *,
    actor: str,
    digest: str,
    resume: bool,
) -> WorkflowSnapshot:
    """Approve once. Resuming never expands the original budget or deadline."""
    if actor != state.plan.created_by or digest != state.plan.digest:
        raise WorkflowError("Approval does not match the operator and plan")
    if not resume:
        if state.status != "awaiting_approval" or state.approval is not None:
            raise WorkflowError("This plan is no longer awaiting approval")
        state = _update(
            state,
            approval=Approval(digest=digest, approved_by=actor, approved_at=now),
            deadline=now + timedelta(seconds=state.plan.budget.max_wall_clock_seconds),
        )
    elif (
        state.status not in ("paused", "interrupted", "waiting_input")
        or state.active
        or not state.approval
        or state.approval.digest != digest
        or state.approval.approved_by != actor
    ):
        raise WorkflowError("Only an idle, approved workflow can resume")
    if (
        any(run.status == "waiting_input" for run in state.current.values())
        and not state.feedback
    ):
        raise WorkflowError("Operator feedback is required before resuming")
    for run in state.current.values():
        if run.status in ("interrupted", "waiting_input"):
            state = _retry(state, run)
    return advance(_update(state, status="running", reason=None), now)


def signal(
    state: WorkflowSnapshot, now: datetime, action: str, feedback: str | None = None
) -> WorkflowSnapshot:
    """Record a stop request before the scheduler cancels or drains children."""
    if state.terminal:
        if action == "cancel" and state.status == "cancelled":
            return state
        raise WorkflowError("Workflow is terminal")
    if action == "cancel":
        return advance(
            _update(state, status="cancelling", reason="operator_cancel"), now
        )
    if action == "pause" and state.status in ("running", "pausing", "paused"):
        return advance(_update(state, status="pausing"), now)
    if action == "inject_feedback" and state.status in ("paused", "waiting_input"):
        if (
            not isinstance(feedback, str)
            or not feedback.strip()
            or len(feedback) > 2048
            or len(state.feedback) >= 8
        ):
            raise WorkflowError("Feedback must be bounded, nonempty operator text")
        return _update(state, feedback=(*state.feedback, feedback))
    raise WorkflowError("Invalid signal for the current workflow state")


def advance(state: WorkflowSnapshot, now: datetime) -> WorkflowSnapshot:
    """Open the ready frontier, or commit a final state only after workers drain."""
    if state.terminal or state.status == "awaiting_approval":
        return state
    if (
        state.status in ("running", "pausing")
        or (state.active and state.status in ("interrupted", "waiting_input"))
    ) and (not state.deadline or state.deadline <= now):
        state = _update(state, status="timing_out", reason="deadline")
    if state.status in ("cancelling", "failing", "timing_out"):
        if state.active:
            return state
        status = {
            "cancelling": "cancelled",
            "failing": "failed",
            "timing_out": "timed_out",
        }
        runs = tuple(
            run.model_copy(
                update={
                    "status": "cancelled",
                    "finished_at": now,
                    "reason": "not_dispatched",
                }
            )
            if run.status in ("ready", "pending")
            else run
            for run in state.runs
        )
        return _update(state, status=status[state.status], runs=runs)
    if all(run.status == "completed" for run in state.current.values()):
        synthesis = next(item for item in state.artifacts if item.kind == "synthesize")
        return _update(
            state, status="completed", report=build_report(state.decisions, synthesis)
        )
    if state.status == "pausing" and not state.active:
        return _update(state, status="paused")
    if state.status != "running":
        return state
    current = state.current
    for spec in state.plan.steps:
        step = current[spec.step_id]
        if step.status != "pending" or any(
            current[key].status != "completed" for key in spec.depends_on
        ):
            continue
        if spec.kind == "synthesize":
            votes = decide(state.artifacts, state.plan.reviewers_required)
            state = _update(state, decisions=votes)
        state = _replace(state, step.model_copy(update={"status": "ready"}))
    return state


def claim_step(state: WorkflowSnapshot, now: datetime) -> WorkflowSnapshot:
    """Persist an attempt and reserve its full allowance before any model call."""
    state = advance(state, now)
    budget = state.plan.budget
    if (
        state.status != "running"
        or not state.approval
        or state.approval.digest != state.plan.digest
        or len(state.active) >= budget.max_concurrent_agents
    ):
        return state
    candidate = next(
        (run for run in state.current.values() if run.status == "ready"), None
    )
    if not candidate:
        return state
    allowance = state.plan.by_id[candidate.step_id].token_budget
    if state.charged_tokens + allowance > budget.max_total_tokens:
        return advance(_update(state, status="failing", reason="token_limit"), now)
    step = candidate.model_copy(
        update={
            "status": "running",
            "started_at": now,
            "charged_tokens": allowance,
        }
    )
    return _replace(state, step)


def _running(state: WorkflowSnapshot, run_id: str) -> WorkflowStepRun:
    run = next((run for run in state.active if run.run_id == run_id), None)
    if not run:
        raise WorkflowError("The step attempt is no longer active")
    return run


def attach(
    state: WorkflowSnapshot,
    run_id: str,
    *,
    child_task_id: str,
    session_id: str,
) -> WorkflowSnapshot:
    """Bind exactly one child to each durable step attempt."""
    run = _running(state, run_id)
    if (
        run.child_task_id
        or not child_task_id
        or not is_session_id(session_id)
        or session_id == state.plan.source_session_id
        or any(
            other.session_id == session_id or other.child_task_id == child_task_id
            for other in state.runs
        )
    ):
        raise WorkflowError("A workflow step must own a fresh isolated child")
    return _replace(
        state,
        run.model_copy(
            update={
                "child_task_id": child_task_id,
                "session_id": session_id,
            }
        ),
    )


def finish_step(
    state: WorkflowSnapshot, now: datetime, run_id: str, result: StepResult
) -> WorkflowSnapshot:
    """Commit validated output, then decide whether another attempt is safe."""
    state = advance(state, now)
    run = _running(state, run_id)
    spec = state.plan.by_id[run.step_id]
    status = result.status
    retry = result.retryable and status in ("failed", "timed_out")
    reported = result.reported_tokens
    if type(reported) is not int or not 0 <= reported <= 2**53 - 1:
        reported = None
    charge = reported if reported is not None else spec.token_budget
    reason = None
    artifact = None
    if state.status in ("cancelling", "timing_out", "failing"):
        status, retry, reason = "cancelled", False, state.reason
    elif charge > spec.token_budget:
        status, retry, reason = "failed", False, "step_token_limit"
    elif status == "completed":
        if not run.child_task_id or not run.session_id:
            raise WorkflowError("Cannot accept output from an unbound child")
        try:
            artifact = parse_artifact(
                workflow_id=state.plan.workflow_id,
                step_id=run.step_id,
                run_id=run_id,
                kind=spec.kind,
                raw=result.text,
                inputs=state.inputs(run.step_id),
                decisions=state.decisions,
            )
        except WorkflowError:
            status, retry, reason = "failed", True, "invalid_handoff"
        else:
            state = _update(state, artifacts=(*state.artifacts, artifact))
    run = run.model_copy(
        update={
            "status": status,
            "reason": reason,
            "reported_tokens": reported,
            "charged_tokens": charge,
            "finished_at": now,
            "artifact_id": artifact.artifact_id if artifact else None,
        }
    )
    state = _replace(state, run)
    if state.status not in ("cancelling", "timing_out", "failing"):
        if status == "waiting_input":
            state = _update(state, status="waiting_input", feedback=())
        elif status == "interrupted":
            state = _update(state, status="interrupted", reason="unknown_child_outcome")
        elif status != "completed":
            if retry and run.attempt < spec.max_attempts:
                state = _retry(state, run)
            else:
                state = _update(state, status="failing", reason=reason or status)
    return advance(state, now)


def interrupt(state: WorkflowSnapshot, now: datetime) -> WorkflowSnapshot:
    """A vanished owner never authorizes automatic replay of unfinished work."""
    for run in state.active:
        state = _replace(
            state,
            run.model_copy(
                update={
                    "status": "interrupted",
                    "finished_at": now,
                    "reason": "owner_exited",
                }
            ),
        )
    if state.status in ("cancelling", "timing_out", "failing", "pausing"):
        return advance(state, now)
    return _update(state, status="interrupted", reason="owner_exited")
