"""Deterministic fake-worker tests for durable dispatch and cancellation."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from penguin.orchestration.dynamic import WorkflowError
from penguin.orchestration.dynamic.records import StepResult
from penguin.orchestration.dynamic.scheduler import WorkflowScheduler
from penguin.orchestration.dynamic.store import WorkflowStore

if TYPE_CHECKING:
    from types import SimpleNamespace

_RESULT = {
    "a": {
        "findings": [
            {
                "id": "one",
                "title": "Bad import",
                "path": "module.py",
                "line": 17,
                "evidence": "Missing import",
            }
        ]
    },
    "b": {"findings": []},
    "reader": {
        "votes": [
            {"finding_id": "a:one", "verdict": "verified", "reason": "Checked line 17"}
        ]
    },
    "final": {
        "priorities": [{"finding_id": "a:one", "recommendation": "Correct the import"}]
    },
}


class _Worker:
    def __init__(self, audit: SimpleNamespace) -> None:
        self.audit = audit
        self.active: set[str] = set()
        self.started = {key: asyncio.Event() for key in _RESULT}
        self.cancelled = set()
        self.holds: dict[str, asyncio.Event] = {}
        self.script: dict[str, list[StepResult | Exception]] = {}
        self.assignments: dict[str, str] = {}
        self.counts: Counter[str] = Counter()
        self.peak = 0

    async def execute(self, plan, run, prompt, admitted):
        key = run.step_id
        self.active.add(key)
        self.counts[key] += 1
        self.peak = max(self.peak, len(self.active))
        self.assignments[key] = prompt
        try:
            persisted = self.audit.store.get(*self.audit.key)
            assert persisted.current[key] == run and run.status == "running"
            assert all(
                persisted.current[step].status == "completed"
                for step in plan.by_id[key].depends_on
            )
            await admitted(f"child_{run.run_id}", f"childsession_{run.run_id}")
            self.started[key].set()
            if key in self.holds:
                await self.holds[key].wait()
            if self.script.get(key):
                item = self.script[key].pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
            return StepResult("completed", json.dumps(_RESULT[key]), reported_tokens=40)
        except asyncio.CancelledError:
            self.cancelled.add(key)
            raise
        finally:
            self.active.remove(key)


def _runtime(h: SimpleNamespace) -> tuple[WorkflowScheduler, _Worker]:
    h.store.create(h.plan)
    worker = _Worker(h)
    return WorkflowScheduler(h.store, worker, poll_seconds=0.01), worker


def _start(scheduler, audit):
    return asyncio.create_task(
        scheduler.run(*audit.store.acquire(*audit.key, audit.plan.digest))
    )


async def _started(worker: _Worker) -> None:
    await asyncio.wait_for(
        asyncio.gather(*(worker.started[key].wait() for key in ("a", "b"))), 4
    )


@pytest.mark.asyncio
async def test_explicit_approval_and_concurrent_frontier_with_evidence(
    audit: SimpleNamespace,
) -> None:
    scheduler, worker = _runtime(audit)
    pending = audit.store.get(*audit.key)
    with pytest.raises(WorkflowError):
        await scheduler.run(pending, "invalid")
    assert not worker.assignments
    worker.holds["a"] = asyncio.Event()
    worker.holds["b"] = asyncio.Event()
    task = _start(scheduler, audit)
    await _started(worker)
    assert set(worker.assignments) == {"a", "b"}
    worker.holds["b"].set()
    worker.holds["a"].set()
    completed = await asyncio.wait_for(task, 4)
    assert completed.status == "completed" and worker.peak == 2
    assert completed.charged_tokens == 160 and len(completed.artifacts) == 4
    assert completed.report.priorities[0].finding_id == "a:one"
    assert "Missing import" not in worker.assignments["b"]
    assert "Missing import" in worker.assignments["reader"]
    assert "a:one" in worker.assignments["final"]
    assert "Missing import" not in repr(audit.store.events(*audit.key))
    assert not worker.active


@pytest.mark.asyncio
async def test_remote_pause_drains_then_explicit_resume_keeps_the_frontier(
    audit: SimpleNamespace,
) -> None:
    scheduler, worker = _runtime(audit)
    worker.holds = {key: asyncio.Event() for key in ("a", "b")}
    task = _start(scheduler, audit)
    await _started(worker)
    remote = WorkflowStore(audit.manager.storage, audit.limits, clock=lambda: audit.now)
    assert remote.signal(*audit.key, "pause").status == "pausing"
    for hold in worker.holds.values():
        hold.set()
    paused = await asyncio.wait_for(task, 4)
    assert paused.status == "paused" and not worker.cancelled
    assert worker.counts == {"a": 1, "b": 1}
    remote.signal(*audit.key, "inject_feedback", "Please double-check the import")
    restarted = WorkflowScheduler(remote, worker)
    done = await restarted.run(
        *remote.acquire(*audit.key, audit.plan.digest, resume=True)
    )
    assert done.status == "completed"
    assert worker.counts == {key: 1 for key in _RESULT}
    assert "double-check" in worker.assignments["reader"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "timeout", "shutdown"])
async def test_every_exit_drains_exact_inflight_children(
    audit: SimpleNamespace, action: str
) -> None:
    scheduler, worker = _runtime(audit)
    worker.holds = {key: asyncio.Event() for key in ("a", "b")}
    task = _start(scheduler, audit)
    await _started(worker)
    if action == "shutdown":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 4)
        state = audit.store.get(*audit.key)
        assert state.status == "interrupted"
    else:
        if action == "cancel":
            audit.store.signal(*audit.key, "cancel")
        else:
            audit.now += timedelta(days=1)
        state = await asyncio.wait_for(task, 4)
        assert state.status == ("cancelled" if action == "cancel" else "timed_out")
    assert not state.active and not worker.active
    assert worker.cancelled == {"a", "b"}
    assert not state.report and not state.artifacts
    assert state.charged_tokens == 16384


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "status", "count"),
    [
        (StepResult("failed", retryable=True), "completed", 2),
        (StepResult("failed"), "failed", 1),
        (StepResult("completed", "malformed"), "completed", 2),
        (StepResult("timed_out"), "failed", 1),
        (TimeoutError(), "failed", 1),
        (StepResult("waiting_input"), "waiting_input", 1),
        (RuntimeError("secret provider response"), "interrupted", 1),
        (StepResult("interrupted"), "interrupted", 1),
    ],
)
async def test_retry_only_with_remaining_budget_and_certain_outcomes(
    audit: SimpleNamespace, outcome: Any, status: str, count: int
) -> None:
    scheduler, worker = _runtime(audit)
    worker.script["a"] = [outcome]
    final = await asyncio.wait_for(_start(scheduler, audit), 4)
    assert final.status == status and not final.active
    assert worker.counts["a"] == count
    assert "secret provider response" not in repr(final.public())
    if count == 2:
        attempts = [run for run in final.runs if run.step_id == "a"]
        assert len({run.run_id for run in attempts}) == 2
        assert len({run.session_id for run in attempts}) == 2
    else:
        assert not final.report and not worker.started["reader"].is_set()


@pytest.mark.asyncio
async def test_cancel_before_first_claim_consumes_nothing(
    audit: SimpleNamespace,
) -> None:
    scheduler, worker = _runtime(audit)
    acquired = audit.store.acquire(*audit.key, audit.plan.digest)
    cancelled = audit.store.signal(*audit.key, "cancel")
    assert await scheduler.run(*acquired) == cancelled
    assert not worker.counts and not cancelled.charged_tokens


@pytest.mark.asyncio
async def test_result_failure_cancels_active_sibling_before_terminal(
    audit: SimpleNamespace,
) -> None:
    scheduler, worker = _runtime(audit)
    worker.holds = {key: asyncio.Event() for key in ("a", "b")}
    worker.script["a"] = [StepResult("failed")]
    task = _start(scheduler, audit)
    await _started(worker)
    worker.holds["a"].set()
    state = await asyncio.wait_for(task, 4)
    assert state.status == "failed" and worker.cancelled == {"b"}
    assert state.current["b"].status == "cancelled"
    assert not state.report and not worker.active


@pytest.mark.asyncio
async def test_checkpoint_failure_drains_workers_and_releases_owner_without_replay(
    audit: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from penguin.orchestration.dynamic import transitions
    from penguin.project.exceptions import StorageError

    scheduler, worker = _runtime(audit)
    worker.holds = {key: asyncio.Event() for key in ("a", "b")}

    def unavailable(*args: Any) -> None:
        raise sqlite3.OperationalError("simulated checkpoint failure")

    monkeypatch.setattr(transitions, "finish_step", unavailable)
    task = _start(scheduler, audit)
    await _started(worker)
    worker.holds["a"].set()
    with pytest.raises(StorageError):
        await asyncio.wait_for(task, 4)
    stored = audit.store.get(*audit.key)
    assert stored.status == "interrupted" and not stored.active
    assert not stored.artifacts and not stored.report
    assert worker.cancelled == {"b"} and not worker.active
    assert worker.counts == {"a": 1, "b": 1}
