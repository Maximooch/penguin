"""Trusted configuration, source ownership and background workflow lifetime."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from penguin.orchestration.dynamic import DynamicLimits, WorkflowError
from penguin.orchestration.dynamic.access import WorkflowUnavailable, load_limits
from penguin.orchestration.dynamic.service import close_workflows
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from tests.multi.responses_wire import reply

if TYPE_CHECKING:
    from pathlib import Path
    from types import SimpleNamespace


def test_only_user_config_can_enable_audits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = tmp_path / "config.yml"
    monkeypatch.setattr(
        "penguin.orchestration.dynamic.access.get_user_config_path", lambda: user
    )
    project = tmp_path / "repo"
    (project / ".penguin").mkdir(parents=True)
    monkeypatch.chdir(project)
    content = "orchestration:\n  dynamic_workflows:\n    enabled: true\n"
    (project / ".penguin" / "config.yml").write_text(content, encoding="utf-8")
    assert not load_limits().enabled
    user.write_text(content, encoding="utf-8")
    assert load_limits().enabled
    for value in (
        "auto: true",
        "require_approval: false",
        "max_agents: 40",
        'max_total_tokens: "100"',
        "unknown: true",
        "not: [",
    ):
        user.write_text(content + "    " + value, encoding="utf-8")
        with pytest.raises(WorkflowUnavailable):
            load_limits()


@pytest.mark.asyncio
async def test_review_then_approve_exact_scope_once(runtime: SimpleNamespace) -> None:
    h = runtime
    preview = await h.service.plan(h.request, h.actor)
    assert preview["directory"] == str(h.repository)
    assert preview["provider"] == "openai" and preview["model"] == "gpt-5.2"
    assert preview["status"] == "awaiting_approval"
    assert "private source session" not in repr(h.planning)
    assert len(h.planning) == 1 and h.planning[0]["tools"] == []
    assert not h.wire.requests
    key = preview["workflow_id"], h.actor
    assert await h.service.preview(*key) == preview
    assert await h.service.list("different") == []
    with pytest.raises(WorkflowError):
        await h.service.approve(*key, "different")
    with pytest.raises(WorkflowError):
        await h.service.approve(key[0], "different", preview["plan_digest"])
    for run in (await h.service.get(*key)).runs:
        field = {"reader": "votes", "final": "priorities"}.get(run.step_id, "findings")
        h.wire.script[run.agent_id] = [reply('{"' + field + '":[]}')]
    approval = await h.service.approve(*key, preview["plan_digest"])
    assert approval.status == "running"
    with pytest.raises(WorkflowError):
        await h.service.approve(*key, preview["plan_digest"])
    async with asyncio.timeout(10):
        while h.service._running:
            await asyncio.sleep(0.01)
    done = await h.service.get(*key)
    assert done.status == "completed" and len(done.artifacts) == 4
    assert len(h.wire.requests) == 4
    assert len(await h.service.list(h.actor)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["source", "roots", "directory", "user_disabled", "model", "permissions", "policy"],
)
async def test_scope_change_invalidates_approval_before_any_worker(
    runtime: SimpleNamespace, change: str
) -> None:
    h = runtime
    preview = await h.service.plan(h.request, h.actor)
    if change == "source":
        h.parent.session.id = "different"
    elif change == "roots":
        h.parent.session.metadata["execution_allowed_roots"] = [
            str(h.manager.workspace_path)
        ]
    elif change == "directory":
        h.parent.session.metadata["directory"] = str(h.manager.workspace_path)
    elif change == "user_disabled":
        h.limits = DynamicLimits()
    elif change == "model":
        h.core.api_client.model_config.model = "different-model"
    elif change == "permissions":
        h.core.tool_manager._permission_enabled = False
    else:
        h.core.tool_manager.agent_policies.register("default", default_tools=[])
    with pytest.raises(WorkflowError):
        await h.service.approve(preview["workflow_id"], h.actor, preview["plan_digest"])
    assert not h.wire.requests
    assert not (await h.service.get(preview["workflow_id"], h.actor)).approval


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        ExecutionContext(agent_id="child"),
        ExecutionContext(approval_policy={"mode": "read_only"}),
        ExecutionContext(subagents_enabled=False),
        ExecutionContext(tool_call_id="untrusted-tool"),
        ExecutionContext(allowed_roots=()),
    ],
)
async def test_operator_must_have_current_authority_before_planner(
    runtime: SimpleNamespace, context: ExecutionContext
) -> None:
    h = runtime
    with execution_context_scope(context), pytest.raises(WorkflowError):
        await h.service.plan(h.request, h.actor)
    assert not h.planning and not h.wire.requests


@pytest.mark.asyncio
async def test_wrong_project_and_child_cannot_plan(runtime: SimpleNamespace) -> None:
    h = runtime
    other = h.manager.create_project("Private", "Restricted")
    with pytest.raises(WorkflowError):
        await h.service.plan(
            h.request.model_copy(update={"project_id": other.id}), h.actor
        )
    h.parent.session.metadata["parentID"] = "other"
    with pytest.raises(WorkflowError):
        await h.service.plan(h.request, h.actor)
    assert not h.planning


@pytest.mark.asyncio
async def test_service_shutdown_interrupts_before_agents_are_removed(
    runtime: SimpleNamespace,
) -> None:
    h = runtime
    preview = await h.service.plan(h.request, h.actor)
    key = preview["workflow_id"], h.actor
    gate = asyncio.Event()
    for run in (await h.service.get(*key)).runs:
        h.wire.script[run.agent_id] = [reply("never", gate=gate)]
    try:
        await h.service.approve(*key, preview["plan_digest"])
        async with asyncio.timeout(6):
            while len(h.wire.requests) < 2:
                await asyncio.sleep(0.01)
        await close_workflows(h.core)
    finally:
        gate.set()
    stopped = await h.service.get(*key)
    assert stopped.status == "interrupted"
    assert not stopped.active and not stopped.artifacts
    assert not h.service._running and not h.service._starting
    assert h.wire.scheduler.stats()["active"] == 0
    assert not hasattr(h.core, "_dynamic_workflow_service")


@pytest.mark.asyncio
async def test_disconnect_and_shutdown_during_approval_never_strand_a_live_lease(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    h = runtime
    preview = await h.service.plan(h.request, h.actor)
    key = preview["workflow_id"], h.actor
    start = threading.Event()
    release = threading.Event()
    acquire = h.service.store.acquire

    def parked(*args, **kwargs):
        start.set()
        assert release.wait(5)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(h.service.store, "acquire", parked)
    request = asyncio.create_task(h.service.approve(*key, preview["plan_digest"]))
    try:
        assert await asyncio.to_thread(start.wait, 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        shutdown = asyncio.create_task(h.service.close())
        await asyncio.sleep(0)
    finally:
        release.set()
    await asyncio.wait_for(shutdown, 5)
    state = await h.service.get(*key)
    assert state.status == "interrupted" and not state.active
    with h.manager.storage._get_connection() as db:
        assert db.execute("SELECT lease FROM dynamic_workflows").fetchone()[0] is None
    assert not h.wire.requests
