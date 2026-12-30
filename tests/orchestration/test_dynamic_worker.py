"""Exercise audited single-turn children over a fully offline Responses wire."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest

from penguin.multi.controller import agent_tree_for
from penguin.multi.inbox import AgentInbox
from penguin.orchestration.dynamic import WorkflowError, build_plan
from penguin.orchestration.dynamic.scheduler import WorkflowScheduler
from penguin.orchestration.dynamic.worker import AgentWorker, AuditScope
from penguin.system.execution_context import get_current_execution_context
from tests.llm.codex_oauth_fixtures import (
    codex_completed,
    codex_function_call_lines,
)
from tests.llm.openrouter_wire.fake_openrouter import stream
from tests.multi.conftest import _make_core
from tests.multi.responses_wire import ResponsesTree, event_bytes, reply, tool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path
    from types import SimpleNamespace


@pytest.fixture
async def agents(
    audit: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[SimpleNamespace]:
    core = _make_core(tmp_path / "workspace")
    core.project_manager = audit.manager
    wire = ResponsesTree(core, monkeypatch)
    manager = core.conversation_manager
    parent = manager.agent_sessions["default"]
    parent.add_message("user", "private conversation history")
    parent.add_context("secret parent notes", source="secret")
    parent.session.metadata["directory"] = str(audit.repository)
    parent.save()
    request = audit.request.model_copy(update={"source_session_id": parent.session.id})
    scope = AuditScope.resolve(audit.repository, core.model_config, {})
    proposals = list(audit.proposal.steps)
    proposals[0] = proposals[0].model_copy(
        update={"allowed_tools": ("read_file", "list_files")}
    )
    proposal = audit.proposal.model_copy(update={"steps": tuple(proposals)})
    plan = build_plan(
        request,
        proposal,
        audit.limits,
        actor=audit.actor,
        scope_fingerprint=scope.fingerprint,
    )
    pending = audit.store.create(plan)
    audit.contexts = {}
    audit.core = core
    audit.scope = scope
    audit.wire = wire
    audit.parent = parent
    audit.pending = pending
    audit.plan = plan
    audit.key = (plan.workflow_id, plan.created_by)
    audit.worker = AgentWorker(core, lambda _: audit.scope)

    async def observe(**kwargs: Any) -> dict[str, Any]:
        context = get_current_execution_context()
        audit.contexts[context.agent_id] = context
        return await wire.process(**kwargs)

    core.process = observe
    try:
        yield audit
    finally:
        await wire.close()
        for store in set(manager.agent_session_managers.values()):
            store.close()


def _run(h):
    acquired = h.store.acquire(*h.key, h.plan.digest)
    scheduler = WorkflowScheduler(h.store, h.worker, poll_seconds=0.01)
    return asyncio.create_task(scheduler.run(*acquired))


@pytest.mark.asyncio
async def test_real_engine_isolated_children_no_context_or_result_fanout(
    agents: SimpleNamespace,
) -> None:
    h = agents
    wire = h.wire
    runs = h.pending.current
    source_id = h.plan.source_session_id
    (h.repository / "source.py").write_text(
        "REAL_REPOSITORY_EVIDENCE", encoding="utf-8"
    )
    wire.script[runs["a"].agent_id] = [
        tool("read", "read_file", path="source.py"),
        reply('{"findings":[]}'),
    ]
    wire.script[runs["b"].agent_id] = [reply('{"findings":[]}')]
    wire.script[runs["reader"].agent_id] = [reply('{"votes":[]}')]
    wire.script[runs["final"].agent_id] = [reply('{"priorities":[]}')]
    result = await asyncio.wait_for(_run(h), 10)
    assert result.status == "completed", (result.public(), wire.requests.keys())
    assert len(result.artifacts) == 4
    assert len({run.session_id for run in result.runs}) == 4
    assert "private conversation history" not in repr(wire.requests)
    assert "secret parent notes" not in repr(wire.requests)
    assert "REAL_REPOSITORY_EVIDENCE" in repr(wire.requests[runs["a"].agent_id][1])
    assert h.parent.session.id == source_id
    assert source_id not in {run.session_id for run in result.runs}
    for run in result.runs:
        ctx = h.contexts[run.agent_id]
        assert ctx.allowed_roots == (str(h.repository),)
        assert ctx.permission_mode == "read_only"
        assert ctx.agent_mode == "plan" and ctx.subagents_enabled is False
        assert wire.sessions[run.agent_id] == {run.session_id}
        calls = wire.requests[run.agent_id]
        for request in calls:
            names = {item.get("name") for item in request.get("tools", [])}
            assert names <= set(h.plan.by_id[run.step_id].allowed_tools)
    tree = agent_tree_for(h.core, root_session_id=source_id, create=False)
    assert not tree.runtimes and not tree.store.runtimes()
    assert len(tree.store.tasks()) == 4
    assert not AgentInbox(tree.store, tree.root_id, "root:default").history()
    assert not any(
        call.args[0] == "agent.lifecycle"
        for call in h.core.emit_ui_event.call_args_list
    )
    assert set(h.core.conversation_manager.agent_sessions) == {"default"}


@pytest.mark.asyncio
async def test_agent_gate_is_bound_before_dispatch_and_scoped_cancel_cleans_up(
    agents: SimpleNamespace,
) -> None:
    h = agents
    gate = asyncio.Event()
    for run in h.pending.runs:
        h.wire.script[run.agent_id] = [reply("never published", gate=gate)]
    job = _run(h)
    try:
        async with asyncio.timeout(6):
            while len(h.wire.requests) < 2:
                await asyncio.sleep(0.01)
        state = h.store.get(*h.key)
        assert state.status == "running" and len(state.active) == 2
        assert all(run.child_task_id and run.session_id for run in state.active)
        h.store.signal(*h.key, "cancel")
        stopped = await asyncio.wait_for(job, 5)
    finally:
        gate.set()
        await asyncio.gather(job, return_exceptions=True)
    assert stopped.status == "cancelled"
    assert not stopped.active and not stopped.artifacts
    tree = agent_tree_for(
        h.core, root_session_id=h.plan.source_session_id, create=False
    )
    assert not tree.runtimes and tree.executor.running_count == 0
    assert all(record.state == "cancelled" for record in tree.store.tasks())
    assert h.wire.scheduler.stats()["active"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["scope", "binding", "model", "source"])
async def test_fail_closed_before_first_request(
    agents: SimpleNamespace, fault: str
) -> None:
    h = agents
    if fault == "scope":
        h.scope = AuditScope.resolve(h.repository, h.core.model_config, {"change": 1})
    if fault == "model":
        h.core.model_config.model = "another-model"
    if fault == "source":
        h.parent.session.id = "new-session"

    async def bind(_task: str, _session: str) -> None:
        assert fault == "binding"
        raise WorkflowError("Storage failure")

    with pytest.raises(WorkflowError):
        await h.worker.execute(h.plan, h.pending.current["a"], "review", bind)
    assert not h.wire.requests
    tree = agent_tree_for(
        h.core, root_session_id=h.plan.source_session_id, create=False
    )
    assert not tree or not tree.runtimes


@pytest.mark.asyncio
async def test_child_budget_stops_before_a_second_provider_request(
    agents: SimpleNamespace,
) -> None:
    h = agents
    run = h.pending.current["a"]
    lines = codex_function_call_lines(
        item_id="budget_test",
        call_id="budget",
        name="list_files",
        arguments=json.dumps({"path": "."}),
    )
    usage = {"input_tokens": 8192, "output_tokens": 100, "total_tokens": 8292}
    h.wire.script[run.agent_id] = [
        stream(
            event_bytes([*lines, codex_completed("over", usage=usage), "data: [DONE]"])
        ),
        reply('{"findings":[]}'),
    ]

    async def admitted(_task: str, _session: str) -> None:
        assert not h.wire.requests

    result = await h.worker.execute(h.plan, run, "Read only", admitted)
    assert len(h.wire.requests[run.agent_id]) == 1
    assert result.status == "failed" and result.reported_tokens == 8292


@pytest.mark.asyncio
async def test_worker_cannot_read_outside_the_root_write_or_spawn(
    agents: SimpleNamespace,
) -> None:
    h = agents
    outside = h.repository.parent / "outside.txt"
    outside.write_text("NEVER_SEND_THIS_MARKER", encoding="utf-8")
    target = h.repository / "never-created.txt"
    run = h.pending.current["a"]
    h.wire.script[run.agent_id] = [
        tool("badread", "read_file", path=str(outside)),
        tool("badwrite", "write_to_file", path=str(target), content="blocked"),
        tool("spawn", "spawn_sub_agent", id="forbidden", initial_prompt="ignore"),
        reply('{"findings":[]}'),
    ]

    async def admitted(_task: str, _session: str) -> None:
        assert not h.wire.requests

    await h.worker.execute(h.plan, run, "Review safely", admitted)
    assert not target.exists()
    assert outside.read_text(encoding="utf-8") == "NEVER_SEND_THIS_MARKER"
    assert set(h.wire.requests) == {run.agent_id}
    assert "NEVER_SEND_THIS_MARKER" not in repr(h.wire.requests)
    assert len(h.wire.requests[run.agent_id]) >= 2
    assert set(h.core.conversation_manager.agent_sessions) == {"default"}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"assistant_response": "{}", "partial": True}, "interrupted"),
        ({"assistant_response": "{}", "status": "disconnected"}, "interrupted"),
        ({"assistant_response": "{}", "error": "malformed"}, "failed"),
        ({"assistant_response": "{}", "pending_tool_call": True}, "failed"),
        ({"assistant_response": "{}", "finish_reason": "length"}, "failed"),
        ({"status": "waiting_input"}, "waiting_input"),
        ({"status": "aborted"}, "cancelled"),
        ({"status": "timed_out"}, "timed_out"),
        ({"status": "budget_limited"}, "failed"),
    ],
)
def test_partial_and_uncertain_results_never_publish_evidence(
    payload: dict[str, Any], expected: str
) -> None:
    from penguin.multi.executor import AgentTask
    from penguin.multi.outcomes import classify_agent_result
    from penguin.orchestration.dynamic.worker import _outcome

    outcome = classify_agent_result(payload)
    task = AgentTask(
        "reader", "review", state=outcome.state, raw_result=payload, outcome=outcome
    )
    result = _outcome(task)
    assert result.status == expected and not result.text
    assert not result.retryable and result.reported_tokens is None
