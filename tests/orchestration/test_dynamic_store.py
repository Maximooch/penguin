"""Durable execution, approval, ownership and fault-injection contracts."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from penguin.orchestration.dynamic import WorkflowError, transitions
from penguin.orchestration.dynamic.records import StepResult
from penguin.orchestration.dynamic.store import WorkflowStore
from penguin.project.exceptions import StorageError
from penguin.runtime.recovery import recovery_sweep

if TYPE_CHECKING:
    from types import SimpleNamespace


def _start(audit: SimpleNamespace) -> str:
    audit.store.create(audit.plan)
    _, lease = audit.store.acquire(*audit.key, audit.plan.digest)
    return lease


def _claim(h, lease):
    return h.store.update(*h.key, lease, transitions.claim_step)


def _finish(h, lease, key, status="completed", raw='{"findings":[]}', tokens=30):
    def settle(state, now):
        run = state.current[key]
        state = transitions.attach(
            state,
            run.run_id,
            child_task_id="child_" + run.run_id,
            session_id="s_" + run.run_id,
        )
        return transitions.finish_step(
            state, now, run.run_id, StepResult(status, raw, tokens)
        )

    return h.store.update(*h.key, lease, settle)


def test_only_creator_can_approve_exact_plan_once_across_connections(
    audit: SimpleNamespace,
) -> None:
    h = audit
    pending = h.store.create(h.plan)
    assert pending.status == "awaiting_approval"
    assert h.manager.runs.get(h.key[0]).kind == "dynamic_workflow"
    assert h.store.list("other") == []
    for method in (h.store.get, h.store.events, h.store.recover):
        with pytest.raises(WorkflowError, match="not found"):
            method(h.key[0], "other")
    with pytest.raises(WorkflowError, match="Approval"):
        h.store.acquire(*h.key, "wrong")

    def approve(_):
        try:
            return h.store.acquire(*h.key, h.plan.digest)
        except WorkflowError:
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(approve, range(10)))
    [(state, owner)] = [item for item in results if item]
    assert state.approval.approved_by == h.actor
    assert [run.status for run in state.runs] == [
        "ready",
        "ready",
        "pending",
        "pending",
    ]
    assert len(_claim(h, owner).active) == 1
    assert len(_claim(h, owner).active) == 2
    assert len(_claim(h, owner).active) == 2
    assert h.store.get(*h.key).charged_tokens == 16384
    assert "private instructions" not in repr(h.store.get(*h.key).public())
    with pytest.raises(WorkflowError, match="ownership"):
        _claim(h, "another")
    assert h.manager.get_task(h.task.id).status.value == "active"


def test_checkpoint_pause_and_resume_keep_completed_steps_and_deadline(
    audit: SimpleNamespace,
) -> None:
    h = audit
    lease = _start(h)
    initial = _claim(h, lease)
    h.now += timedelta(seconds=50)
    assert h.store.signal(*h.key, "pause").status == "pausing"
    assert _claim(h, lease).current["b"].status == "ready"
    state = _finish(h, lease, "a")
    assert state.status == "paused"
    h.store = WorkflowStore(h.manager.storage, h.limits, clock=lambda: h.now)
    h.now += timedelta(seconds=60)
    resumed, lease = h.store.acquire(*h.key, h.plan.digest, resume=True)
    assert resumed.deadline == initial.deadline
    assert resumed.current["a"].status == "completed"
    _claim(h, lease)
    _finish(h, lease, "b")
    _claim(h, lease)
    _finish(h, lease, "reader", raw='{"votes":[]}')
    _claim(h, lease)
    completed = _finish(h, lease, "final", raw='{"priorities":[]}')
    assert completed.status == "completed" and completed.report.verified == ()
    assert h.store.get(*h.key) == completed
    assert completed.charged_tokens == 120
    assert h.manager.runs.get(h.key[0]).status == "succeeded"
    assert len(h.manager.runs.list(task_id=h.task.id)) == 5
    for run in completed.runs:
        projection = h.manager.runs.get(run.run_id)
        assert projection.session_id == run.session_id
        assert projection.parent_run_id == h.key[0] and projection.status == "succeeded"
    events = h.store.events(*h.key)
    assert events[0]["type"] == "workflow.plan.created"
    assert [item["type"] for item in events].count(
        "workflow.verification.completed"
    ) == 1
    assert [item["type"] for item in events].count("workflow.artifact.created") == 4
    assert events[10:] == h.store.events(*h.key, after=events[9]["sequence"])
    assert "private instructions" not in repr(events)
    with pytest.raises(WorkflowError):
        h.store.signal(*h.key, "cancel")


def test_workflow_recovery_owns_dead_process_and_never_implicitly_replays(
    audit: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = audit
    owner = _start(h)
    in_flight = _claim(h, owner)
    [attempt] = in_flight.active
    monkeypatch.setattr("penguin.runtime.recovery.owner_has_exited", lambda *_: True)
    later = h.now + timedelta(hours=4)
    assert recovery_sweep(h.manager.storage, now=later).settled == 0
    assert h.manager.runs.get(attempt.run_id).status == "running"
    assert h.manager.runs.get(h.key[0]).status == "running"
    assert h.store.recover(*h.key).status == "running"
    monkeypatch.setattr(
        "penguin.orchestration.dynamic.store.owner_has_exited", lambda _: True
    )
    interrupted = h.store.recover(*h.key)
    assert interrupted.status == "interrupted"
    assert interrupted.current["a"].status == "interrupted"
    assert h.manager.runs.get(attempt.run_id).status == "stale"
    assert h.store.recover(*h.key) == interrupted
    with pytest.raises(WorkflowError):
        _finish(h, owner, "a")
    resumed, lease = h.store.acquire(*h.key, h.plan.digest, resume=True)
    assert resumed.current["a"].attempt == 2 and owner != lease
    assert resumed.current["a"].run_id != attempt.run_id
    assert resumed.charged_tokens == 8192


def test_signalling_process_does_not_take_over_a_live_worker(
    audit: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = audit
    lease = _start(h)
    _claim(h, lease)
    monkeypatch.setattr(
        "penguin.orchestration.dynamic.store.local_process_owner", lambda: {"pid": 4}
    )
    h.store.signal(*h.key, "pause")
    with h.manager.storage._get_connection() as db:
        owner = json.loads(
            db.execute("SELECT owner FROM dynamic_workflows").fetchone()[0]
        )
        assert owner != {"pid": 4}
    assert h.store.signal(*h.key, "cancel").status == "cancelling"
    done = _finish(h, lease, "a")
    assert done.status == "cancelled" and not done.artifacts
    assert all(item.status == "cancelled" for item in done.runs)
    assert h.store.signal(*h.key, "cancel") == done
    with pytest.raises(WorkflowError):
        h.store.acquire(*h.key, h.plan.digest, resume=True)


def test_waiting_child_needs_explicit_feedback_and_remaining_attempts(
    audit: SimpleNamespace,
) -> None:
    h = audit
    lease = _start(h)
    _claim(h, lease)
    waiting = _finish(h, lease, "a", status="waiting_input")
    assert waiting.status == "waiting_input"
    run = h.manager.runs.get(waiting.current["a"].run_id)
    assert run.status == "skipped" and run.status_reason == "waiting_input"
    with pytest.raises(WorkflowError, match="feedback"):
        h.store.acquire(*h.key, h.plan.digest, resume=True)
    h.store.signal(*h.key, "inject_feedback", "Check only the code")
    state, lease = h.store.acquire(*h.key, h.plan.digest, resume=True)
    assert state.current["a"].attempt == 2 and state.feedback
    _claim(h, lease)
    _finish(h, lease, "a", status="waiting_input")
    h.store.signal(*h.key, "inject_feedback", "Try again")
    with pytest.raises(WorkflowError, match="authorized attempts"):
        h.store.acquire(*h.key, h.plan.digest, resume=True)


def test_project_membership_and_fault_roll_back_snapshot_jobs_and_events(
    audit: SimpleNamespace,
) -> None:
    h = audit
    other = h.manager.create_project("Other", "Other")
    with pytest.raises(WorkflowError, match="belong"):
        h.store.create(h.plan.model_copy(update={"project_id": other.id}))
    with h.manager.storage._get_connection() as db:
        db.execute(
            "CREATE TRIGGER prevent_step BEFORE INSERT ON dynamic_events "
            "WHEN NEW.type='workflow.step.pending' BEGIN "
            "SELECT RAISE(ABORT,'forced failure'); END"
        )
        db.commit()
    with pytest.raises(StorageError):
        h.store.create(h.plan)
    assert h.store.list(h.actor) == []
    assert h.manager.runs.list() == []


@pytest.mark.parametrize("reason", ["invalid_handoff", "step_token_limit", "deadline"])
def test_retries_limits_and_deadline_never_publish_false_success(
    audit: SimpleNamespace, reason: str
) -> None:
    h = audit
    lease = _start(h)
    _claim(h, lease)
    if reason == "invalid_handoff":
        retry = _finish(h, lease, "a", raw="not json")
        assert retry.current["a"].attempt == 2
        _claim(h, lease)
        state = _finish(h, lease, "a", raw="not json")
    elif reason == "step_token_limit":
        state = _finish(h, lease, "a", tokens=9999)
    else:
        h.now += timedelta(days=1)
        state = _finish(h, lease, "a")
    assert state.status in ("failed", "timed_out") and state.reason == reason
    assert not state.artifacts and not state.report
