"""Clock, ownership, persistence and authorization contracts for timed goals."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.core_runtime import goal_authorization, process_lifecycle, session_goals
from penguin.core_runtime.goal_continuation import (
    GoalSupervisor,
    has_unsettled_tools,
    maybe_continue_goal_if_idle,
)
from penguin.core_runtime.session_goal_runtime import (
    GoalRunConflictError,
    goal_run_owner_id,
    run_session_goal,
)
from penguin.core_runtime.session_goal_store import (
    get_session_goal_lock,
    load_session_goal_record,
    save_session_goal,
    set_session_goal,
)
from penguin.core_runtime.session_goals import (
    GOAL_METADATA_KEY,
    GoalConflictError,
    GoalValidationError,
    normalize_goal,
    parse_goal_duration,
    remaining_goal_seconds,
)
from penguin.daemon.state import Layout
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.runtime_event_ledger import RuntimeEventLedger
from penguin.system.session_manager import SessionManager
from penguin.system.state import Session
from penguin.web.schemas.session_goal import SessionGoalUpdateRequest
from penguin.web.services.session_goal import clear_goal, set_goal_time, update_goal
from tests.core_runtime.test_session_goal_runtime import (
    _BlockingRunMode,
    _Core,
    _RunMode,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_SID = "timed"
_OBJECTIVE = "Privately validate the benchmark and its edge cases"
_PARTIAL = {
    "status": "pending_review",
    "finish_status": "partial",
    "finish_summary": "Validated the first case",
    "iterations": 3,
    "usage": {"total_tokens": 77},
    "action_results": [{"status": "ok"}],
}
_DONE = {
    "status": "pending_review",
    "finish_status": "done",
    "finish_summary": "Verified.",
}


@pytest.fixture
def reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], _Core]]:
    """Each open has an independent manager and process-local runtime state."""
    home = tmp_path / "private controls"
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(home))
    workspace = tmp_path / "workspace"
    project = tmp_path / "project"
    project.mkdir()
    stores = []

    def open_core() -> _Core:
        store = SessionManager(str(workspace / "conversations"), auto_save_interval=0)
        stores.append(store)
        if len(stores) == 1:
            assert store.save_session(
                Session(id=_SID, metadata={"directory": str(project.resolve())})
            )
        session = store.load_session(_SID)
        assert session is not None
        core = _Core(session, dict(_PARTIAL))
        manager = core.conversation_manager
        manager.workspace_path = workspace
        manager.session_manager = store
        manager.agent_session_managers = {"default": store}
        manager.conversation.session = session

        def load(sid: str, **kwargs: Any) -> bool:
            manager.conversation.session = store.load_session(sid, **kwargs)
            return manager.conversation.session is not None

        manager.conversation.load = load
        return core

    yield open_core
    for store in stores:
        store.close()


def _layout(core: _Core) -> Layout:
    return Layout.for_workspace(core.conversation_manager.workspace_path)


def _pending(core: _Core) -> list[str]:
    return list(goal_authorization.pending_sessions(_layout(core)))


def _current(core: _Core) -> dict[str, Any]:
    goal = load_session_goal_record(core, _SID, require_goal=True).goal
    assert goal is not None
    return goal


def _timed(core: _Core, *, seconds: int = 18000) -> dict[str, Any]:
    return set_session_goal(
        core, _SID, objective=_OBJECTIVE, time_budget_seconds=seconds
    )


def _advance(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    now = datetime.now(timezone.utc) + timedelta(seconds=seconds)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr(session_goals, "datetime", Clock)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("5h", 18000),
        ("1h30m", 5400),
        ("2h10m3s", 7803),
        ("45m", 2700),
        ("90s", 90),
        ("2H", 7200),
    ],
)
def test_explicit_wall_clock_duration(value: str, expected: int) -> None:
    assert parse_goal_duration(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "5",
        "0m",
        "-1h",
        "1ms",
        "NaN",
        "1.5h",
        "1h1h",
        "5m1h",
        "1h 2m",
        "9999999999h",
    ],
)
def test_reject_ambiguous_or_unbounded_duration(value: str) -> None:
    with pytest.raises(GoalValidationError):
        parse_goal_duration(value)


def test_partially_corrupt_budgets_fail_closed(reopen: Callable[[], _Core]) -> None:
    goal = _timed(reopen())
    assert normalize_goal({**goal, "time_budget_seconds": True}) is None
    assert normalize_goal({**goal, "time_budget_deadline": "2026-01-01"}) is None
    assert normalize_goal({**goal, "budget_attempts": -1}) is None
    assert (
        normalize_goal({k: v for k, v in goal.items() if k != "time_budget_deadline"})
        is None
    )


@pytest.mark.asyncio
async def test_lost_goal_tool_ack_pauses_without_a_transcript_record(
    reopen: Callable[[], _Core],
) -> None:
    from penguin.project import ProjectManager
    from penguin.tools.runtime import ToolCall, execute_tool_calls_serially

    writes = []

    class LostReceipt(_BlockingRunMode):
        async def _start(self, **_kwargs: Any) -> dict[str, Any]:
            def send(call: ToolCall) -> None:
                writes.append(call.operation_id)
                raise ConnectionError("Lost reply")

            await execute_tool_calls_serially(
                [ToolCall("one", "send", {}, "responses")], send
            )
            return _DONE

    core = reopen()
    _timed(core)
    result = await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=LostReceipt)
    assert result["status"] == "paused"
    assert result["result"]["status"] == "uncertain_tool_outcome"
    assert not _pending(core)
    restarted = reopen()
    assert not await maybe_continue_goal_if_idle(
        restarted, _SID, run_mode_factory=LostReceipt
    )
    assert restarted.run_mode is None
    manager = ProjectManager(core.conversation_manager.workspace_path)
    [run] = manager.runs.list()
    assert run.kind == "session_goal" and run.status == "interrupted"
    [action] = manager.runs.actions(run.run_id)
    assert action.state == "unknown" and writes == [action.operation_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["read_file", "send"])
async def test_goal_receipt_precedes_session_checkpoint(
    reopen: Callable[[], _Core], tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.core_runtime import session_goal_runtime
    from penguin.core_runtime.goal_attempts import GoalAttempts
    from penguin.project import ProjectManager
    from penguin.tools.runtime import ToolCall, execute_tool_calls_serially

    core = reopen()
    goal = _timed(core)
    run_id = "goalrun_checkpoint"
    claimed = {
        **goal,
        "active_run_owner": goal_run_owner_id(2**30),
        "active_run_id": run_id,
        "revision": goal["revision"] + 1,
    }
    assert save_session_goal(core, _SID, claimed, expected_revision=goal["revision"])

    async def worker() -> dict[str, Any]:
        await execute_tool_calls_serially(
            [ToolCall("once", tool, {}, "responses")], lambda _: "received"
        )
        return _PARTIAL

    await GoalAttempts(core, _SID, goal["id"]).execute(run_id, "default", worker)
    # Simulate process loss after the local receipt, before saving the session.
    monkeypatch.setattr(session_goal_runtime, "confirmed_dead_owner", lambda _: True)
    monkeypatch.setattr(
        session_goal_runtime, "_live_owner_pid_elsewhere", lambda _: None
    )
    restarted = reopen()
    response = await maybe_continue_goal_if_idle(
        restarted, _SID, run_mode_factory=_RunMode
    )
    assert restarted.run_mode is None
    manager = ProjectManager(core.conversation_manager.workspace_path)
    [action] = manager.runs.actions(run_id)
    assert action.state == "acknowledged"
    assert action.review_required == (tool == "send")
    if tool == "send":
        assert response["status"] == "uncertain_tool_outcome"
        assert _current(restarted)["status"] == "paused" and not _pending(restarted)
    else:
        assert response["status"] == "interrupted"
        assert _current(restarted)["status"] == "active"


@pytest.mark.asyncio
async def test_partial_then_done_across_manager_restart(
    reopen: Callable[[], _Core],
) -> None:
    core = reopen()
    goal = await update_goal(
        core,
        _SID,
        SessionGoalUpdateRequest(objective=_OBJECTIVE, time_budget_seconds=18000),
    )
    assert _pending(core) == [_SID]
    [file] = _layout(core).directory.glob("goal-*.json")
    assert _OBJECTIVE not in file.read_text()
    attempt = await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode)
    assert attempt["status"] == "active"
    assert attempt["goal"]["budget_attempts"] == 1
    assert attempt["goal"]["tokens_used"] == 77

    restarted = reopen()
    restarted.run_mode_result = dict(_DONE)
    finished = await maybe_continue_goal_if_idle(
        restarted, _SID, run_mode_factory=_RunMode
    )
    assert finished["status"] == "complete"
    assert finished["goal"]["time_budget_deadline"] == goal["time_budget_deadline"]
    assert finished["goal"]["budget_attempts"] == 2
    assert finished["goal"]["tokens_used"] == 77
    assert (
        await maybe_continue_goal_if_idle(restarted, _SID, run_mode_factory=_RunMode)
        is None
    )
    assert not _pending(core)


@pytest.mark.asyncio
async def test_budget_expires_during_downtime_with_durable_attempt_evidence(
    reopen: Callable[[], _Core], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = reopen()
    _timed(core)
    first = await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode)
    assert first["status"] == "active"
    restarted = reopen()
    _advance(monkeypatch, 18001)
    assert remaining_goal_seconds(_current(restarted)) == 0
    exhausted = await maybe_continue_goal_if_idle(
        restarted, _SID, run_mode_factory=_RunMode
    )
    assert restarted.run_mode is None
    assert exhausted["status"] == "time_budget_reached"
    result = exhausted["result"]
    assert result["evidence"]["attempts"] == 1
    assert result["evidence"]["actions"] == 1
    assert result["evidence"]["iterations"] == 3
    assert result["evidence"]["goal_tokens_used"] == 77
    assert not result["evidence"]["acceptance_confirmed"]
    assert "Validated the first case" in result["message"]
    assert "Acceptance is unconfirmed" in result["message"]
    assert _current(reopen())["last_result"] == result
    assert _current(restarted)["status"] == "paused"
    with pytest.raises(GoalConflictError, match="new time budget"):
        set_session_goal(restarted, _SID, status="active")
    assert not _pending(restarted)

    ledger = RuntimeEventLedger(tmp_path / "events.db")
    for source in (core, restarted):
        for call in source.event_bus.emit.await_args_list:
            event = call.args[1]
            if event.get("type") == "session.goal.updated":
                assert ledger.append(event["runtime_event"])
    replay = ledger.newest(limit=20)
    statuses = {event["payload"]["status"] for event in replay}
    assert {"running", "active", "time_budget_reached"} <= statuses
    payload = next(
        event["payload"]
        for event in replay
        if event["payload"]["status"] == "time_budget_reached"
    )
    assert payload["runID"] == first["goal"]["last_run_id"]
    assert payload["attempt"] == 1 and payload["total_tokens"] == 77
    assert payload["action_count"] == 1 and payload["iterations"] == 3
    await set_goal_time(restarted, _SID, "30m")
    await update_goal(restarted, _SID, SessionGoalUpdateRequest(status="active"))
    renewed = [
        call.args[1]["properties"]["status"]
        for call in restarted.event_bus.emit.await_args_list
        if call.args[1]["type"] == "session.goal.updated"
    ]
    assert renewed[-2:] == ["paused", "active"]
    assert _current(restarted)["last_result"] == result


@pytest.mark.asyncio
async def test_attach_budget_while_work_runs_and_enforce_it_on_that_attempt(
    reopen: Callable[[], _Core],
) -> None:
    core = reopen()
    set_session_goal(core, _SID, objective=_OBJECTIVE)
    task = asyncio.create_task(
        run_session_goal(core, _SID, run_mode_factory=_BlockingRunMode)
    )
    await asyncio.wait_for(core.run_started.wait(), 2)
    assert core._goal_budget_windows[_SID].timer.when() is None
    updated = await set_goal_time(core, _SID, "5h")
    assert updated["budget_attempts"] == 1
    timer = core._goal_budget_windows[_SID].timer
    assert 17990 <= timer.when() - asyncio.get_running_loop().time() <= 18000
    timer.reschedule(asyncio.get_running_loop().time())
    result = await asyncio.wait_for(task, 2)
    assert result["status"] == "time_budget_reached"
    assert _current(core)["active_run_id"] is None
    assert not process_lifecycle.busy_session_ids(core)
    assert not _pending(core)
    core._emit_opencode_stream_chunk.assert_awaited_once()
    assert not core._goal_budget_windows


@pytest.mark.asyncio
async def test_user_pause_and_clear_fence_late_success_and_revoke_right_to_resume(
    reopen: Callable[[], _Core],
) -> None:
    core = reopen()
    core.run_mode_result = dict(_DONE)
    _timed(core)
    task = asyncio.create_task(
        maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_BlockingRunMode)
    )
    await asyncio.wait_for(core.run_started.wait(), 2)
    await update_goal(core, _SID, SessionGoalUpdateRequest(status="paused"))
    assert not _pending(core)
    core.run_release.set()
    assert (await task)["status"] == "paused"
    assert _current(reopen())["status"] == "paused"
    extended = await set_goal_time(core, _SID, "30m")
    assert extended["status"] == "paused" and not _pending(core)
    await update_goal(core, _SID, SessionGoalUpdateRequest(status="active"))
    assert _pending(core) == [_SID]
    await clear_goal(core, _SID)
    assert not _pending(core)
    assert (
        await maybe_continue_goal_if_idle(reopen(), _SID, run_mode_factory=_RunMode)
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["request", "gate", "mutation", "stream", "adapter"])
async def test_idle_check_never_waits_behind_another_session_operation(
    reopen: Callable[[], _Core], busy: str
) -> None:
    core = reopen()
    _timed(core)
    if busy == "request":
        process_lifecycle.track_session_task(core, _SID, asyncio.current_task())
    elif busy == "gate":
        await process_lifecycle.get_session_request_gate(core, _SID).acquire()
    elif busy == "mutation":
        await get_session_goal_lock(core, _SID).acquire()
    elif busy == "stream":
        core._opencode_stream_states = {_SID: {"active": True}}
    else:
        core._tui_adapters = {_SID: SimpleNamespace(_session_status="busy")}
    assert (
        await asyncio.wait_for(
            maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode), 0.5
        )
        is None
    )
    assert _current(core)["budget_attempts"] == 0 and core.run_mode is None


@pytest.mark.asyncio
async def test_stale_peer_cannot_claim_same_goal(
    reopen: Callable[[], _Core],
) -> None:
    first = reopen()
    _timed(first)
    stale = reopen()
    task = asyncio.create_task(
        maybe_continue_goal_if_idle(first, _SID, run_mode_factory=_BlockingRunMode)
    )
    await asyncio.wait_for(first.run_started.wait(), 2)
    try:
        assert (
            await maybe_continue_goal_if_idle(first, _SID, run_mode_factory=_RunMode)
            is None
        )
        assert (
            await maybe_continue_goal_if_idle(stale, _SID, run_mode_factory=_RunMode)
            is None
        )
        with pytest.raises(GoalRunConflictError):
            await run_session_goal(stale, _SID, run_mode_factory=_RunMode)
        assert not process_lifecycle.get_session_request_gate(stale, _SID).locked()
        assert stale.run_mode is None
    finally:
        first.run_release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "replace", "clear", "rearm"])
async def test_stale_operator_cannot_overwrite_another_process_claim(
    reopen: Callable[[], _Core], action: str
) -> None:
    first = reopen()
    _timed(first)
    stale = reopen()
    task = asyncio.create_task(
        maybe_continue_goal_if_idle(first, _SID, run_mode_factory=_BlockingRunMode)
    )
    await asyncio.wait_for(first.run_started.wait(), 2)
    try:
        with pytest.raises(GoalConflictError):
            if action == "clear":
                await clear_goal(stale, _SID)
            elif action == "replace":
                await update_goal(
                    stale,
                    _SID,
                    SessionGoalUpdateRequest(objective="Replacement", replace=True),
                )
            elif action == "pause":
                await update_goal(
                    stale, _SID, SessionGoalUpdateRequest(status="paused")
                )
            else:
                await set_goal_time(stale, _SID, "15m")
        assert _current(reopen()) == _current(first)
        assert _pending(first) == [_SID]
    finally:
        first.run_release.set()
        await task


@pytest.mark.asyncio
async def test_unsaved_authorization_does_not_rearm_a_goal(
    reopen: Callable[[], _Core], monkeypatch: pytest.MonkeyPatch
) -> None:
    core = reopen()
    original = _timed(core)

    def fail(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(goal_authorization, "atomic_write_text", fail)
    with pytest.raises(session_goals.GoalPersistenceError):
        await set_goal_time(core, _SID, "4m")
    assert _current(reopen()) == original == _current(core)
    assert goal_authorization.approved_session(core, _SID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "directory",
        "objective",
        "model",
        "budget",
        "owner",
        "registration",
        "ordinary",
    ],
)
async def test_workspace_metadata_alone_cannot_authorize_work(
    reopen: Callable[[], _Core], change: str, tmp_path: Path
) -> None:
    core = reopen()
    if change == "ordinary":
        set_session_goal(core, _SID, objective=_OBJECTIVE)
    else:
        _timed(core)
    manager = core.conversation_manager.session_manager
    session = manager.current_session
    md = session.metadata
    goal = md[GOAL_METADATA_KEY]
    if change == "missing":
        (manager.base_path / f"{_SID}.json").unlink()
    elif change == "registration":
        [path] = _layout(core).directory.glob("goal-*.json")
        path.unlink()
    elif change != "ordinary":
        if change == "directory":
            other = tmp_path / "different"
            other.mkdir()
            md["directory"] = str(other)
        elif change == "objective":
            goal["objective"] = "silently changed"
        elif change == "model":
            md.update(model_id="another", provider_id="other")
        elif change == "budget":
            goal["time_budget_seconds"] += 100
        elif change == "owner":
            goal["active_run_id"] = "forged"
            goal["revision"] += 1
        assert manager.save_session(session)
    assert (
        await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode) is None
    )
    assert core.run_mode is None
    if change == "missing":
        assert not (manager.base_path / f"{_SID}.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner", ["legacy", "remote", "alive", "same", "dead", "unsettled"]
)
async def test_restart_requires_dead_owner_and_settled_tools(
    reopen: Callable[[], _Core], owner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = reopen()
    goal = _timed(core)
    claims = {
        "legacy": "old-server",
        "remote": "goalowner_" + "d" * 32 + "@remote-host:123",
        "same": goal_run_owner_id(),
        "alive": goal_run_owner_id(os.getppid()),
        "dead": goal_run_owner_id(2**30),
        "unsettled": goal_run_owner_id(2**30),
    }
    claim = {
        **goal,
        "active_run_owner": claims[owner],
        "active_run_id": "old-run",
        "revision": goal["revision"] + 1,
    }
    if owner == "unsettled":
        session = core.conversation_manager.session_manager.current_session
        session.tool_call_records = [{"call_id": "write", "name": "edit"}]
    assert save_session_goal(core, _SID, claim, expected_revision=goal["revision"])
    if os.name == "nt":
        import psutil

        monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid != 2**30)
    else:

        def check_pid(pid: int, signal: int) -> None:
            assert signal == 0
            if pid == 2**30:
                raise ProcessLookupError

        monkeypatch.setattr(os, "kill", check_pid)
    restarted = reopen()
    response = await maybe_continue_goal_if_idle(
        restarted, _SID, run_mode_factory=_RunMode
    )
    assert restarted.run_mode is None
    if owner == "dead":
        assert response["status"] == "interrupted"
        assert _current(restarted)["active_run_id"] is None
        assert (
            await maybe_continue_goal_if_idle(
                restarted, _SID, run_mode_factory=_RunMode
            )
        )["status"] == "active"
    elif owner == "unsettled":
        assert response["status"] == "uncertain_tool_outcome"
        assert _current(restarted)["status"] == "paused"
        assert not _pending(restarted)
    else:
        assert response is None
        assert _current(restarted)["active_run_id"] == "old-run"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        ({"status": "provider_error"}, "blocked"),
        ({"status": "provider_error", "finish_status": "partial"}, "blocked"),
        ({"status": "waiting_input", "finish_status": "partial"}, "blocked"),
        ({"status": "aborted", "finish_status": "partial"}, "paused"),
        ({"status": "unknown", "finish_status": "partial"}, "blocked"),
        ({"status": "provider_recoverable_error"}, "usage_limited"),
        ({"status": "waiting_input"}, "blocked"),
        ({"status": "pending_review", "finish_status": "blocked"}, "blocked"),
        ({"status": "pending_review"}, "paused"),
        ({"status": "iterations_exceeded"}, "paused"),
        ({"status": "aborted"}, "paused"),
        ({"status": "timeout"}, "paused"),
    ],
)
async def test_nonprogress_outcomes_stop_idle_retries(
    reopen: Callable[[], _Core], outcome: dict[str, Any], state: str
) -> None:
    core = reopen()
    _timed(core)
    core.run_mode_result = outcome
    response = await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode)
    assert response["status"] == state
    assert not _pending(core)
    assert (
        await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode) is None
    )


@pytest.mark.parametrize(
    "status",
    ["running", "pending", "requires_approval", "awaiting_approval", "started"],
)
def test_unfinished_result_requires_review_even_without_call_record(
    status: str,
) -> None:
    session = Session(id=_SID)
    record = {"call_id": "write", "status": status}
    session.tool_result_records = [record]
    assert has_unsettled_tools(session)
    session.add_tool_result_record({**record, "status": "completed"})
    assert not has_unsettled_tools(session)
    session.tool_result_records = []
    message = SimpleNamespace(
        role="tool", metadata={"tool_call_id": "write", "status": status}
    )
    session.messages = [message]
    assert has_unsettled_tools(session)
    message.metadata["status"] = "completed"
    assert not has_unsettled_tools(session)
    message.metadata["tool_call_id"] = []
    assert has_unsettled_tools(session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        ExecutionContext(session_id="other-session"),
        ExecutionContext(agent_id="other-agent"),
        ExecutionContext(agent_mode="plan"),
        ExecutionContext(allowed_roots=()),
    ],
)
async def test_scoped_request_cannot_enroll_outside_its_authority(
    reopen: Callable[[], _Core], scope: ExecutionContext
) -> None:
    core = reopen()
    with (
        execution_context_scope(scope),
        pytest.raises(GoalConflictError, match="scope"),
    ):
        await update_goal(
            core,
            _SID,
            SessionGoalUpdateRequest(objective=_OBJECTIVE, time_budget_seconds=60),
        )
    assert not _pending(core)
    assert load_session_goal_record(reopen(), _SID).goal is None


@pytest.mark.asyncio
async def test_idempotent_create_retry_cannot_reauthorize_missing_permit(
    reopen: Callable[[], _Core],
) -> None:
    core = reopen()
    request = SessionGoalUpdateRequest(
        objective=_OBJECTIVE,
        time_budget_seconds=60,
        display_command=f"/goal {_OBJECTIVE} /time 60s",
        client_message_id="request",
    )
    original = await update_goal(core, _SID, request)
    [path] = _layout(core).directory.glob("goal-*.json")
    path.unlink()
    assert await update_goal(core, _SID, request) == original
    assert not _pending(core)


@pytest.mark.asyncio
async def test_restarted_attempt_preserves_permission_constraints(
    reopen: Callable[[], _Core],
) -> None:
    core = reopen()
    with (
        execution_context_scope(
            ExecutionContext(
                session_id=_SID,
                permission_mode="read_only",
                approval_policy={"mode": "deny"},
            )
        ),
        pytest.raises(GoalConflictError, match="policy"),
    ):
        _timed(core)
    with execution_context_scope(
        ExecutionContext(session_id=_SID, subagents_enabled=False)
    ):
        _timed(core)
    fresh = reopen()
    seen = []

    class Inspect(_RunMode):
        def __init__(self, core: _Core, **kwargs: Any) -> None:
            seen.append(get_current_execution_context())
            super().__init__(core, **kwargs)

    await maybe_continue_goal_if_idle(fresh, _SID, run_mode_factory=Inspect)
    [scope] = seen
    assert scope.session_id == _SID and scope.agent_id == "default"
    assert scope.allowed_roots == (scope.directory,)
    assert scope.subagents_enabled is False
    if hasattr(scope, "require_existing_session"):
        assert scope.require_existing_session
    assert scope.approval_policy is None and scope.permission_mode is None


@pytest.mark.asyncio
async def test_failed_checkpoint_never_leaks_the_request_gate(
    reopen: Callable[[], _Core], monkeypatch: pytest.MonkeyPatch
) -> None:
    core = reopen()
    _timed(core)

    def fail(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(goal_authorization, "atomic_write_text", fail)
    with pytest.raises(session_goals.GoalPersistenceError, match="authorize"):
        await maybe_continue_goal_if_idle(core, _SID, run_mode_factory=_RunMode)
    assert _current(core)["active_run_id"] is None
    assert not process_lifecycle.get_session_request_gate(core, _SID).locked()
    assert core.run_mode is None


@pytest.mark.asyncio
async def test_shutdown_drains_goal_and_next_daemon_can_continue(
    reopen: Callable[[], _Core], monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.core_runtime import goal_continuation

    core = reopen()
    _timed(core)

    async def attempt(core: _Core, sid: str) -> Any:
        return await maybe_continue_goal_if_idle(
            core, sid, run_mode_factory=_BlockingRunMode
        )

    monkeypatch.setattr(goal_continuation, "maybe_continue_goal_if_idle", attempt)
    worker = GoalSupervisor(core, _layout(core))
    await worker.sweep()
    await asyncio.wait_for(core.run_started.wait(), 2)
    await worker.sweep()
    assert len(worker.tasks) == 1
    worker.begin_shutdown()
    assert core._goal_supervisor_stopping
    await asyncio.wait_for(worker.stop(), 2)
    snapshot = _current(core)
    assert snapshot["status"] == "active"
    assert snapshot["last_result"]["status"] == "interrupted"
    assert snapshot["active_run_id"] is None and not worker.tasks
    fresh = reopen()
    fresh.run_mode_result = dict(_DONE)
    assert (await maybe_continue_goal_if_idle(fresh, _SID, run_mode_factory=_RunMode))[
        "status"
    ] == "complete"


@pytest.mark.asyncio
async def test_raw_chat_command_does_not_reserve_its_own_goal_gate(
    reopen: Callable[[], _Core],
) -> None:
    from functools import partial

    from penguin.web.routes import MessageRequest, handle_chat_message

    core = reopen()
    record = load_session_goal_record(core, _SID)
    project = record.session.metadata["directory"]
    core.runtime_config = SimpleNamespace(
        workspace_root=str(core.conversation_manager.workspace_path),
        project_root=project,
        active_root=project,
    )
    core._opencode_session_directories = {_SID: project}
    core.run_session_goal = partial(run_session_goal, core, run_mode_factory=_RunMode)
    response = await handle_chat_message(
        MessageRequest(
            session_id=_SID,
            directory=project,
            text="/goal Verify the benchmark /time 5h",
        ),
        core=core,
    )
    assert response["goal"]["time_budget_seconds"] == 18000
    assert response["goal"]["budget_attempts"] == 1
    assert response["status"] == "active"
    assert response["goal"]["objective"] == "Verify the benchmark"
    assert not process_lifecycle.busy_session_ids(core)
