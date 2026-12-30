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


@pytest.fixture
async def runtime(audit, tmp_path, monkeypatch):
    """Use a scripted planner and real Engine wire with no network transport."""
    from penguin.llm.contracts import FinishReason, LLMCallStatus
    from penguin.orchestration.dynamic.service import DynamicWorkflowService
    from penguin.system.execution_context import get_current_execution_context
    from tests.multi.conftest import _make_core
    from tests.multi.responses_wire import ResponsesTree

    core = _make_core(tmp_path / "workspace")
    core.project_manager = audit.manager
    wire = ResponsesTree(core, monkeypatch)
    parent = core.conversation_manager.agent_sessions["default"]
    parent.session.metadata["directory"] = str(audit.repository)
    parent.add_message("user", "private source session")
    parent.save()
    audit.request = audit.request.model_copy(
        update={"source_session_id": parent.session.id}
    )
    audit.parent = parent
    audit.core = core
    audit.wire = wire
    audit.planning = []

    class Planner:
        def __init__(self, *, model_config):
            assert model_config is not core.api_client.model_config
            self.model_config = model_config

        async def get_response_result(self, **kwargs):
            assert get_current_execution_context() is None
            audit.planning.append(kwargs)
            return SimpleNamespace(
                status=LLMCallStatus.COMPLETED,
                error=None,
                pending_tool_call=None,
                finish_reason=FinishReason.STOP,
                text=audit.proposal.model_dump_json(),
            )

    audit.service = DynamicWorkflowService(
        core, limits=lambda: audit.limits, planner_client=Planner
    )
    core._dynamic_workflow_service = audit.service
    try:
        yield audit
    finally:
        await audit.service.close()
        await wire.close()
        for store in set(core.conversation_manager.agent_session_managers.values()):
            store.close()
