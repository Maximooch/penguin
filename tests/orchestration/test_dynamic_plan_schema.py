"""Strict plan validation must precede approval and child admission."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hypothesis import given, settings, strategies as st

from penguin.llm.contracts import FinishReason, LLMCallResult, LLMCallStatus
from penguin.orchestration.dynamic import (
    AuditRequest,
    DynamicLimits,
    DynamicWorkflowPlanner,
    WorkflowBudget,
    WorkflowError,
    WorkflowPlan,
    WorkflowProposal,
    build_plan,
    validate_plan,
)
from penguin.orchestration.dynamic.schema import read_json


def _steps() -> list[dict]:
    return [
        {
            "step_id": "a",
            "kind": "explore",
            "title": "A",
            "prompt": "Read A",
            "allowed_tools": ["read_file"],
        },
        {"step_id": "b", "kind": "explore", "title": "B", "prompt": "Read B"},
        {
            "step_id": "r",
            "kind": "review",
            "title": "Check",
            "prompt": "Verify",
            "depends_on": ["a", "b"],
        },
        {
            "step_id": "z",
            "kind": "synthesize",
            "title": "Report",
            "prompt": "Rank",
            "depends_on": ["r"],
        },
    ]


def _plan(steps: list[dict], **budget) -> WorkflowPlan:
    request = AuditRequest(
        source_session_id="session",
        project_id="project",
        objective="Audit networking",
        budget=WorkflowBudget(**budget),
    )
    proposal = read_json(WorkflowProposal, json.dumps({"steps": steps}))
    return build_plan(
        request,
        proposal,
        DynamicLimits(enabled=True),
        actor="operator",
        scope_fingerprint="a" * 64,
    )


def test_complete_preview_covers_authority_and_exact_digest() -> None:
    plan = _plan(_steps())
    restored = read_json(WorkflowPlan, plan.model_dump_json())
    assert restored == plan and restored.digest == plan.digest
    assert restored.preview()["tools"] == ["read_file"]
    assert restored.preview()["steps"] == [
        step.model_dump(mode="json") for step in plan.steps
    ]
    assert restored.preview()["approval_required"]
    assert restored.preview()["max_dispatches"] == 4
    assert restored.model_copy(update={"created_by": "other"}).digest != plan.digest
    with pytest.raises(WorkflowError, match="disabled"):
        validate_plan(plan, DynamicLimits())


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (0, {"step_id": "r"}),
        (0, {"step_id": "../x"}),
        (0, {"kind": "implement"}),
        (0, {"mutation_policy": "workspace_write"}),
        (0, {"allowed_tools": ["execute"]}),
        (0, {"allowed_tools": ["read_file"] * 2}),
        (0, {"depends_on": ["missing"]}),
        (2, {"depends_on": ["a"]}),
        (0, {"depends_on": ["r"]}),
        (0, {"depends_on": ["a"]}),
        (3, {"allowed_tools": ["read_file"]}),
        (0, {"max_attempts": True}),
        (3, {"depends_on": ["r", "r"]}),
        (3, {"depends_on": ["a", "r"]}),
        (3, {"kind": "review"}),
        (0, {"prompt": " "}),
        (0, {"prompt": "X" * 4097}),
        (0, {"persona": "admin"}),
        (1, {"token_budget": 100_000}),
        (0, {"timeout_seconds": 1800}),
        (0, {"agent_mode": "build"}),
    ],
)
def test_mutating_unreachable_and_unbounded_steps_fail_closed(
    index: int, change: dict
) -> None:
    steps = _steps()
    steps[index].update(change)
    with pytest.raises(WorkflowError):
        _plan(steps)


def test_retries_consume_authorized_slots_and_raise_review_quorum() -> None:
    steps = _steps()
    steps[0]["max_attempts"] = 3
    with pytest.raises(WorkflowError, match="attempts"):
        _plan(steps, max_agents=4)
    with pytest.raises(WorkflowError, match="quorum"):
        _plan(steps)
    steps.insert(-1, {**steps[-2], "step_id": "refuter", "kind": "refute"})
    steps[-1]["depends_on"].append("refuter")
    plan = _plan(steps)
    assert plan.risk_level == "high" and plan.reviewers_required == 2
    with pytest.raises(WorkflowError, match="quorum"):
        validate_plan(plan, DynamicLimits(enabled=True, high_risk_requires_reviewers=3))


@settings(max_examples=48, deadline=None)
@given(st.lists(st.sampled_from(("a", "b", "r", "z", "missing")), max_size=4))
def test_arbitrary_discovery_edges_only_admit_reachable_acyclic_graphs(
    edges: list[str],
) -> None:
    steps = _steps()
    steps[0]["depends_on"] = edges
    if edges in ([], ["b"]):
        assert _plan(steps).steps[0].depends_on == tuple(edges)
    else:
        with pytest.raises(WorkflowError):
            _plan(steps)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "truncated",
        "tools",
        "partial",
        "markdown",
        "duplicate",
        "actor",
        "oversize",
    ],
)
async def test_planner_cannot_smuggle_execution_authority_or_incomplete_output(
    failure: str | None,
) -> None:
    raw = json.dumps({"steps": _steps()})
    if failure == "markdown":
        raw = "~~~json\n" + raw + "\n~~~"
    if failure == "duplicate":
        raw = '{"steps":[],' + raw[1:]
    if failure == "actor":
        raw = '{"created_by":"root",' + raw[1:]
    if failure == "oversize":
        raw += " " * 65_536
    result = LLMCallResult(
        text=raw,
        pending_tool_call=failure == "tools",
        status=LLMCallStatus.FATAL_ERROR
        if failure == "partial"
        else LLMCallStatus.COMPLETED,
        finish_reason=FinishReason.LENGTH
        if failure == "truncated"
        else FinishReason.STOP,
    )
    client = SimpleNamespace(get_response_result=AsyncMock(return_value=result))
    request = AuditRequest(
        source_session_id="session", project_id="project", objective="Audit"
    )
    planner = DynamicWorkflowPlanner(client, DynamicLimits(enabled=True))
    invoke = planner.plan(request, actor="owner", scope_fingerprint="a" * 64)
    if failure:
        with pytest.raises(WorkflowError):
            await invoke
    else:
        assert (await invoke).created_by == "owner"
    client.get_response_result.assert_awaited_once()
    parameters = client.get_response_result.await_args.kwargs
    assert parameters["tools"] == [] and not parameters["stream"]


@pytest.mark.asyncio
async def test_disabled_and_over_budget_plans_cost_no_tokens() -> None:
    request = AuditRequest(
        source_session_id="session", project_id="p", objective="Audit"
    )
    for limits in (DynamicLimits(), DynamicLimits(enabled=True, max_total_tokens=10)):
        client = SimpleNamespace(get_response_result=AsyncMock())
        with pytest.raises(WorkflowError):
            await DynamicWorkflowPlanner(client, limits).plan(
                request, actor="user", scope_fingerprint="a" * 64
            )
        client.get_response_result.assert_not_awaited()
