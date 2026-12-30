"""Exercise real local project ledgers and Engine dispatch without a provider."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from penguin.daemon.state import Layout
from penguin.engine import Engine, EngineSettings
from penguin.llm.contracts import FinishReason, LLMCallResult
from penguin.llm.model_config import ModelConfig
from penguin.project.manager import ProjectManager
from penguin.prompt.workspace import add_workspace_context, workspace_session
from penguin.scheduler import ScheduledJob, SchedulerService
from penguin.system.conversation import ConversationSystem
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.session_manager import SessionManager

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class _Provider:
    system_prompt = "Base policy"

    def __init__(self) -> None:
        self.model_config = ModelConfig(
            provider="fixture",
            model="test-model",
            client_preference="native",
            streaming_enabled=False,
            max_context_window_tokens=32_000,
            max_output_tokens=1200,
        )
        self.client_handler = self
        self.calls = []
        self.active = asyncio.Event()
        self.finished = asyncio.Event()
        self.hold = False
        self.finish_reason = FinishReason.STOP
        self.cost = 0.0002

    def get_last_finish_reason(self) -> FinishReason:
        return self.finish_reason

    def get_last_usage(self) -> dict[str, Any]:
        return {
            "input_tokens": 30,
            "output_tokens": 12,
            "total_tokens": 42,
            "cost": self.cost,
        }

    async def get_response_result(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMCallResult:
        self.calls.append(
            (
                add_workspace_context(self, messages),
                get_current_execution_context(),
                kwargs,
            )
        )
        self.active.set()
        try:
            if self.hold:
                await asyncio.Event().wait()
            return LLMCallResult(text="Private report", completed_event_seen=True)
        finally:
            self.finished.set()


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[SimpleNamespace]:
    layout = Layout(tmp_path / "workspace", tmp_path / "private")
    manager = ProjectManager(layout.workspace)
    store = SessionManager(
        str(layout.workspace / "conversations"), auto_save_interval=0
    )
    current = ConversationSystem(session_manager=store)
    current.session.metadata["title"] = "Interactive"
    current.session.messages.clear()
    base = SimpleNamespace(
        conversation=current, core=None, workspace_path=layout.workspace
    )
    provider = _Provider()
    tools = MagicMock()
    tools._core = None
    engine = Engine(EngineSettings(), base, provider, tools, MagicMock())
    bus = SimpleNamespace(send=AsyncMock(return_value=True))
    core = SimpleNamespace(engine=engine, project_manager=manager, message_bus=bus)
    fake = SimpleNamespace(
        now=datetime(2026, 12, 1, tzinfo=timezone.utc),
        manager=manager,
        provider=provider,
        store=store,
        core=core,
        job=ScheduledJob(
            "daily",
            "Private heartbeat",
            "fixture",
            "test-model",
            3,
            1000,
            cron_expression="* * * * *",
            delivery="human",
        ),
        engine=engine,
        tools=tools,
        bus=bus,
        current=current,
        layout=layout,
    )
    fake.service = SchedulerService(manager, layout, core=core, clock=lambda: fake.now)
    try:
        yield fake
    finally:
        store.close()


async def _tick(h: SimpleNamespace) -> Any:
    h.now += timedelta(seconds=60)
    assert await h.service.sweep() == 1
    return (await h.service.attempts(h.job.id))[0]


@pytest.mark.asyncio
async def test_real_engine_isolates_turn_and_publishes_only_a_reference(
    harness: SimpleNamespace,
) -> None:
    h = harness
    sid = h.current.session.id
    assert await h.service.add_job(h.job) == "daily"
    assert await h.service.sweep() == 0
    with workspace_session():
        result = await _tick(h)
    assert result.status == "succeeded"
    assert result.delivery == "delivered"
    assert result.session_id != sid
    assert h.current.session.id == sid and not h.current.session.messages
    assert h.store.current_session.id == sid
    report = h.store.read_session(result.session_id).session
    assert report.metadata["run_id"] == result.run_id
    assert report.messages[-1].content == "Private report"
    assert "visibility" not in report.messages[-1].metadata
    assert report.messages[-2].metadata["visibility"] == "internal"
    [message] = h.bus.send.await_args.args
    assert message.recipient == "human" and message.session_id == result.session_id
    assert "Private" not in repr(message)
    assert "Private" not in repr(await h.service.list_jobs())
    assert "Private" not in repr(await h.service.attempts("daily"))
    [call] = h.provider.calls
    packet, scope, kwargs = call
    assert "Private heartbeat" in str(packet) and "Interactive" not in str(packet)
    assert scope.permission_mode == "read_only" and scope.agent_mode == "plan"
    assert scope.subagents_enabled is False and scope.session_id == result.session_id
    assert not kwargs.get("tools") and not kwargs.get("stream")
    h.tools.execute_tool.assert_not_called()
    assert not h.engine._pending_scoped_conversation_managers
    [job] = await h.service.list_jobs()
    assert job.remaining_runs == 2
    assert h.manager.automations.state(job.automation_id).accounted_micros == 200
    assert h.manager.runs.get(result.run_id).status == "succeeded"
    next_report = await _tick(h)
    assert next_report.session_id != result.session_id
    assert "Private report" not in str(h.provider.calls[-1][0])


@pytest.mark.asyncio
async def test_heartbeat_reacts_only_to_changed_ready_work_and_never_claims_it(
    harness: SimpleNamespace,
) -> None:
    h = harness
    project = h.manager.create_project("P", "Monitor")
    job = replace(
        h.job, cron_expression=None, interval_seconds=60, project_id=project.id
    )
    await h.service.add_job(job)
    assert (await _tick(h)).reason == "no_ready_tasks"
    assert not h.provider.calls
    task = h.manager.create_task("Inspect report", "Review", project.id)
    assert (await _tick(h)).status == "succeeded"
    assert "Inspect report" in str(h.provider.calls[0][0])
    assert h.manager.get_task(task.id).status.value == "active"
    assert (await _tick(h)).reason == "unchanged"
    assert len(h.provider.calls) == 1
    h.manager.claim_task(task.id, owner="other")
    assert (await _tick(h)).reason == "no_ready_tasks"
    h.manager.release_task_claim(task.id, "other")
    assert (await _tick(h)).status == "succeeded"
    assert len(h.provider.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["provider", "model", "api_base", "agent", "policy", "paused"]
)
async def test_target_and_ledger_gates_run_before_the_first_token(
    harness: SimpleNamespace, change: str
) -> None:
    h = harness
    await h.service.add_job(h.job)
    [state] = await h.service.list_jobs()
    if change == "agent":
        h.engine.default_agent_id = "another"
    elif change == "policy":
        h.manager.automations.configure(
            state.automation_id,
            replace(
                h.job.policy,
                max_run_cost_micros=50,
            ),
        )
    elif change == "paused":
        h.manager.automations.set_paused(state.automation_id, paused=True)
    else:
        setattr(h.provider.model_config, change, "untrusted")
    attempt = await _tick(h)
    assert attempt.status == "skipped"
    assert attempt.reason in {
        "target_unavailable",
        "policy_changed",
        "automation_paused",
    }
    assert not h.provider.calls
    assert (await h.service.list_jobs())[0].remaining_runs == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["shutdown", "remove", "pause", "cancel"])
async def test_dispatched_turn_is_drained_and_never_reissued(
    harness: SimpleNamespace, interrupt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness
    monkeypatch.setattr("penguin.scheduler.service._REVOKE_SECONDS", 0.01)
    h.provider.hold = True
    await h.service.add_job(h.job)
    h.now += timedelta(minutes=1)
    worker = asyncio.create_task(h.service.sweep())
    await asyncio.wait_for(h.provider.active.wait(), timeout=2)
    restarted = SchedulerService(h.manager, h.layout, core=h.core, clock=lambda: h.now)
    assert await restarted.sweep() == 0
    if interrupt == "shutdown":
        h.service.begin_shutdown()
    elif interrupt == "pause":
        await restarted.set_paused(h.job.id, paused=True)
    elif interrupt == "remove":
        assert await restarted.remove_job(h.job.id)
    else:
        worker.cancel()
    if interrupt == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await worker
    else:
        assert await asyncio.wait_for(worker, timeout=3) == 1
    assert h.provider.finished.is_set()
    [result] = await restarted.attempts(h.job.id)
    assert result.status == "cancelled"
    assert h.manager.runs.get(result.run_id).status == "cancelled"
    assert await restarted.sweep() == 0
    assert len(h.provider.calls) == 1
    h.bus.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_unattended_registration_rejects_agent_and_cross_workspace(
    harness: SimpleNamespace,
) -> None:
    h = harness
    with execution_context_scope(ExecutionContext(agent_id="default")):
        with pytest.raises(PermissionError):
            await h.service.add_job(h.job)
        with pytest.raises(PermissionError):
            await h.service.sweep()
    with pytest.raises(ValueError, match="workspace"):
        SchedulerService(
            h.manager, replace(h.layout, workspace=h.layout.workspace.parent)
        )
    assert not h.layout.directory.exists()


@pytest.mark.asyncio
async def test_incomplete_or_over_budget_report_never_announced(
    harness: SimpleNamespace,
) -> None:
    h = harness
    await h.service.add_job(h.job)
    h.provider.finish_reason = FinishReason.LENGTH
    incomplete = await _tick(h)
    assert incomplete.status == "failed"
    h.provider.finish_reason = FinishReason.STOP
    h.provider.cost = 1
    over = await _tick(h)
    assert over.status == "failed" and over.reason == "cost_overrun"
    assert (await _tick(h)).reason == "automation_paused"
    h.bus.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_hung_provider_times_out_and_releases_the_hold(
    harness: SimpleNamespace,
) -> None:
    h = harness
    await h.service.add_job(replace(h.job, timeout_seconds=1))
    h.provider.hold = True
    result = await asyncio.wait_for(_tick(h), timeout=5)
    assert result.status == "timed_out"
    assert h.provider.finished.is_set()
    [state] = await h.service.list_jobs()
    budget = h.manager.automations.state(state.automation_id)
    assert budget.running == budget.reserved_micros == 0
    assert budget.unknown_cost_runs == 1
    assert budget.accounted_micros == h.job.maximum_micros
    assert not h.engine._pending_scoped_conversation_managers
    h.bus.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_rechecks_assignment_immediately_before_model_dispatch(
    harness: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = harness
    await h.service.add_job(h.job)
    prior = h.manager.automations.trigger

    async def swap(*args, **kwargs):
        h.provider.model_config.model = "another"
        return await prior(*args, **kwargs)

    monkeypatch.setattr(h.manager.automations, "trigger", swap)
    result = await _tick(h)
    assert result.status == "cancelled"
    assert not h.provider.calls
    [state] = await h.service.list_jobs()
    assert state.remaining_runs == h.job.max_runs
    assert h.manager.automations.state(state.automation_id).accounted_micros == 0


@pytest.mark.asyncio
async def test_undelivered_notification_does_not_retry_a_completed_dispatch(
    harness: SimpleNamespace,
) -> None:
    h = harness
    await h.service.add_job(h.job)
    h.bus.send.side_effect = RuntimeError("untrusted provider detail")
    result = await _tick(h)
    assert result.delivery == "failed" and result.status == "succeeded"
    assert "untrusted" not in repr(result)
    assert await h.service.sweep() == 0
    assert len(h.provider.calls) == 1


@pytest.mark.asyncio
async def test_absent_schedule_ledger_and_model_are_never_implicit_consent(
    harness: SimpleNamespace,
) -> None:
    h = harness
    operator = SchedulerService(h.manager, h.layout, clock=lambda: h.now)
    with pytest.raises(RuntimeError, match="daemon"):
        await operator.sweep()
    assert not h.layout.directory.exists()
    await operator.add_job(h.job)
    with pytest.raises(ValueError, match="already exists"):
        await operator.add_job(h.job)
    with h.manager.storage._get_connection() as db:
        assert db.execute("SELECT COUNT(*) FROM automations").fetchone()[0] == 1
        db.execute("DELETE FROM automations")
        db.commit()
    assert (await _tick(h)).status == "failed"
    assert not h.provider.calls


@pytest.mark.asyncio
async def test_daemon_starts_on_readiness_and_drains_before_session_store_close(
    harness: SimpleNamespace,
) -> None:
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from penguin.daemon.gateway import GatewayController
    from penguin.daemon.state import DEFAULT_PORT, claim

    h = harness
    h.provider.hold = True
    h.now = datetime.now(timezone.utc) - timedelta(minutes=2)
    await h.service.add_job(h.job)
    startup = SimpleNamespace(phase="starting")
    server = SimpleNamespace(should_exit=False)
    closed = False

    @asynccontextmanager
    async def lifespan(app):
        nonlocal closed
        app.state.startup = startup
        app.state.core = h.core
        yield
        [attempt] = await h.service.attempts(h.job.id)
        assert attempt.status == "cancelled"
        assert h.manager.runs.get(attempt.run_id).status == "cancelled"
        assert h.provider.finished.is_set()
        closed = True

    app = FastAPI(lifespan=lifespan)
    with claim(h.layout, "127.0.0.1", DEFAULT_PORT) as owner:
        controller = GatewayController(h.layout, owner)
        controller.configure(app, server)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
            assert controller.scheduler_task is None and not h.provider.calls
            startup.phase = "ready"
            await asyncio.wait_for(h.provider.active.wait(), timeout=4)
            assert controller.scheduler_task is not None
            assert not controller.scheduler_task.done()
        assert controller.scheduler_task.done() and not controller.failed
    assert closed
