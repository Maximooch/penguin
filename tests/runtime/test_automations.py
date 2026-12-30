"""Manual and event deliveries respect durable admission, spend and failure limits."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from penguin.project import ProjectManager, TaskStatus
from penguin.run_mode import RunMode
from penguin.runtime.automation_policy import (
    AutomationBudget,
    AutomationLimit,
    AutomationOutcome,
    AutomationPolicy,
)
from penguin.runtime.recovery import recovery_sweep
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path) -> ProjectManager:
    manager = ProjectManager(tmp_path)
    manager.automations.configure(
        "daily",
        AutomationPolicy(
            total_cost_micros=100, max_run_cost_micros=70, pause_after_failures=2
        ),
    )
    return manager


@pytest.mark.asyncio
async def test_competing_deliveries_dispatch_once_and_keep_skipped_receipt(
    manager: ProjectManager, tmp_path: Path
) -> None:
    other = ProjectManager(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def once(budget: AutomationBudget) -> AutomationOutcome:
        assert budget.remaining_micros == 60
        assert not entered.is_set()
        entered.set()
        await release.wait()
        return AutomationOutcome("succeeded", 29)

    options = dict(operation=once, idempotency_key="private-event", maximum_micros=60)
    pending = asyncio.create_task(manager.automations.trigger("daily", **options))
    await asyncio.wait_for(entered.wait(), 3)
    replay = await other.automations.trigger("daily", **options)
    assert replay.status == "running" and replay.idempotency_key != "private-event"
    with pytest.raises(ValueError, match="Conflicting"):
        await other.automations.trigger("daily", **{**options, "maximum_micros": 61})
    with pytest.raises(ValueError, match="in-flight"):
        other.automations.configure("daily", AutomationPolicy(100, 100))
    skipped = await other.automations.trigger(
        "daily", **{**options, "idempotency_key": "second"}
    )
    assert skipped.status == "skipped" and skipped.status_reason == "concurrency_limit"
    state = other.automations.state("daily")
    assert state.running == 1 and state.reserved_micros == 60
    release.set()
    settled = await asyncio.wait_for(pending, 3)
    assert settled.status == "succeeded" and settled.run_id == replay.run_id
    assert await other.automations.trigger("daily", **options) == settled
    assert (
        await other.automations.trigger(
            "daily", **{**options, "idempotency_key": "second"}
        )
        == skipped
    )
    assert other.automations.state("daily").accounted_micros == 29


@pytest.mark.asyncio
async def test_prior_cost_and_inflight_holds_share_one_budget(
    manager: ProjectManager,
) -> None:
    control = manager.automations
    control.configure("daily", AutomationPolicy(100, 70, max_concurrent=3))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def without_receipt(budget):
        entered.set()
        await release.wait()
        return AutomationOutcome("succeeded")

    first = asyncio.create_task(
        control.trigger(
            "daily",
            idempotency_key="one",
            maximum_micros=60,
            operation=without_receipt,
        )
    )
    await asyncio.wait_for(entered.wait(), 3)
    blocked = AsyncMock()
    for limit, reason in [(41, "total_cost_limit"), (71, "run_cost_limit")]:
        run = await control.trigger(
            "daily",
            idempotency_key=reason,
            maximum_micros=limit,
            operation=blocked,
        )
        assert run.status_reason == reason
    release.set()
    await first
    state = control.state("daily")
    assert state.unknown_cost_runs == 1 and state.accounted_micros == 60
    again = await control.trigger(
        "daily",
        idempotency_key="four",
        maximum_micros=41,
        operation=blocked,
    )
    assert again.status_reason == "total_cost_limit"
    blocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_callback_must_reserve_before_dispatch_and_repeated_failures_pause(
    manager: ProjectManager, tmp_path: Path
) -> None:
    control = manager.automations
    paid = AsyncMock()

    async def over_budget(budget: AutomationBudget) -> AutomationOutcome:
        await budget.call(21, paid)
        return AutomationOutcome("succeeded", 21)

    for key in ["first", "second"]:
        with pytest.raises(AutomationLimit):
            await control.trigger(
                "daily",
                idempotency_key=key,
                operation=over_budget,
                maximum_micros=20,
            )
    paid.assert_not_awaited()
    restarted = ProjectManager(tmp_path).automations
    assert restarted.state("daily").pause_reason == "failure_limit"
    blocked = await restarted.trigger(
        "daily",
        idempotency_key="third",
        operation=over_budget,
        maximum_micros=20,
    )
    assert blocked.status_reason == "automation_paused"
    restarted.set_paused("daily", paused=False)
    assert not restarted.state("daily").consecutive_failures
    await restarted.trigger(
        "daily",
        idempotency_key="next",
        maximum_micros=10,
        operation=AsyncMock(return_value=AutomationOutcome("succeeded", 0)),
    )
    assert restarted.state("daily").accounted_micros == 40


@pytest.mark.asyncio
async def test_actual_overrun_pauses_before_next_delivery(
    manager: ProjectManager,
) -> None:
    control = manager.automations
    run = await control.trigger(
        "daily",
        idempotency_key="over",
        maximum_micros=10,
        operation=AsyncMock(return_value=AutomationOutcome("succeeded", 12)),
    )
    assert run.status == "failed" and run.status_reason == "cost_overrun"
    assert control.state("daily").pause_reason == "cost_overrun"
    assert control.state("daily").accounted_micros == 12


def test_crash_recovery_releases_holds_and_applies_failure_limit_once(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    control = manager.automations
    control.configure("daily", AutomationPolicy(100, 70, pause_after_failures=1))
    run, admitted = control._admit("daily", "lost", 30, None)
    assert admitted and control.state("daily").running == 1
    monkeypatch.setattr("penguin.runtime.recovery.owner_has_exited", lambda owner: True)
    later = datetime.now(timezone.utc) + timedelta(minutes=6)
    assert recovery_sweep(manager.storage, now=later).settled == 1
    assert recovery_sweep(manager.storage, now=later).settled == 0
    assert manager.runs.get(run.run_id).status == "stale"
    state = control.state("daily")
    assert state.consecutive_failures == 1 and state.pause_reason == "failure_limit"
    assert state.running == 0 and state.accounted_micros == 30


@pytest.mark.asyncio
async def test_real_runmode_inherits_scope_and_stops_at_manual_review(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = manager.create_task("Check", "read only")
    core = SimpleNamespace(project_manager=manager, emit_event=AsyncMock())
    run_mode = RunMode(core=core)
    monkeypatch.setattr(run_mode, "_setup_event_handlers", lambda: None)
    scope = ExecutionContext(agent_id="operator", permission_mode="read_only")

    async def execute(*args):
        assert get_current_execution_context() == scope
        assert manager.get_task(task.id).status == TaskStatus.RUNNING
        return {
            "status": "pending_review",
            "finish_status": "done",
            "message": "Reviewed",
            "usage": {"cost": 0.0000201, "cost_source": "provider"},
        }

    operation = AsyncMock(side_effect=execute)
    monkeypatch.setattr(run_mode, "_execute_task", operation)
    with execution_context_scope(scope):
        result = await manager.automations.run_task(
            "daily", run_mode, task.id, idempotency_key="invoke", maximum_micros=40
        )
        repeated = await manager.automations.run_task(
            "daily", run_mode, task.id, idempotency_key="invoke", maximum_micros=40
        )
    assert result == repeated and result.status == "pending_review"
    assert manager.automations.state("daily").accounted_micros == 21
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW
    [child] = [r for r in manager.runs.list() if r.kind == "task_execution"]
    assert child.parent_run_id == result.run_id
    assert len(manager.runs.evidence(child.run_id)) == 5
    operation.assert_awaited_once()


@pytest.mark.parametrize("bad", [-1, True, float("nan"), 1.2, 2**64])
def test_costs_are_bounded_integer_micros(bad) -> None:
    with pytest.raises(ValueError):
        AutomationPolicy(bad, 0)
    with pytest.raises(ValueError):
        AutomationOutcome("succeeded", bad)


@pytest.mark.asyncio
async def test_cancelled_delivery_retains_charge_and_is_never_replayed(
    manager: ProjectManager,
) -> None:
    entered = asyncio.Event()
    drained = asyncio.Event()

    async def work(budget: AutomationBudget) -> AutomationOutcome:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            drained.set()
        raise AssertionError("unexpected release")

    options = dict(idempotency_key="cancel-me", maximum_micros=40)
    control = manager.automations
    pending = asyncio.create_task(control.trigger("daily", operation=work, **options))
    await asyncio.wait_for(entered.wait(), 3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert drained.is_set()
    never = AsyncMock()
    replay = await control.trigger("daily", operation=never, **options)
    assert replay.status == "cancelled"
    never.assert_not_awaited()
    state = control.state("daily")
    assert state.running == 0 and state.reserved_micros == 0
    assert state.accounted_micros == 40 and state.unknown_cost_runs == 1


@pytest.mark.asyncio
async def test_missing_finish_never_submits_a_task_for_approval(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = manager.create_task("Verify", "Inspect result")
    run_mode = RunMode(
        core=SimpleNamespace(project_manager=manager, emit_event=AsyncMock())
    )
    monkeypatch.setattr(run_mode, "_setup_event_handlers", lambda: None)
    monkeypatch.setattr(
        run_mode,
        "_execute_task",
        AsyncMock(
            return_value={
                "status": "pending_review",
                "message": "Interrupted",
                "usage": {"cost_source": "estimated", "cost": 0.000001},
            }
        ),
    )
    result = await manager.automations.run_task(
        "daily", run_mode, task.id, idempotency_key="partial", maximum_micros=22
    )
    assert result.status == "failed"
    assert manager.automations.state("daily").accounted_micros == 22
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE
