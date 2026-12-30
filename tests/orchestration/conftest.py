"""Temporary local project, fake time and a small bounded discovery graph."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from penguin.orchestration.dynamic import (
    AuditRequest,
    DynamicLimits,
    WorkflowBudget,
    WorkflowProposal,
    WorkflowStepSpec,
    build_plan,
)
from penguin.orchestration.dynamic.store import WorkflowStore
from penguin.project.manager import ProjectManager

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def audit(tmp_path: Path) -> SimpleNamespace:
    repository = tmp_path / "repository"
    repository.mkdir()
    manager = ProjectManager(tmp_path / "workspace")
    project = manager.create_project("Audit", "Review", workspace_path=repository)
    task = manager.create_task("Network", "Inspect", project.id)
    scope = SimpleNamespace(
        manager=manager,
        project=project,
        task=task,
        repository=repository,
        actor="operator",
        limits=DynamicLimits(enabled=True),
        now=datetime(2026, 12, 30, 12, tzinfo=timezone.utc),
    )
    request = AuditRequest(
        objective="Audit the code",
        project_id=project.id,
        task_id=task.id,
        source_session_id="source",
        budget=WorkflowBudget(max_concurrent_agents=2),
    )
    steps = tuple(
        WorkflowStepSpec(
            step_id=key,
            kind=kind,
            depends_on=deps,
            title=key,
            prompt="private instructions",
            max_attempts=2 if key == "a" else 1,
        )
        for key, kind, deps in (
            ("a", "explore", ()),
            ("b", "explore", ()),
            ("reader", "review", ("a", "b")),
            ("final", "synthesize", ("reader",)),
        )
    )
    scope.request = request
    scope.proposal = WorkflowProposal(steps=steps)
    scope.plan = build_plan(
        request,
        scope.proposal,
        scope.limits,
        actor=scope.actor,
        scope_fingerprint="a" * 64,
    )
    scope.key = (scope.plan.workflow_id, scope.actor)
    scope.store = WorkflowStore(manager.storage, scope.limits, clock=lambda: scope.now)
    return scope
