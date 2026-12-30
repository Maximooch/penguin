"""Exercise the private scheduler store with independent database connections."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from penguin.daemon.state import Layout
from penguin.scheduler import ScheduledJob
from penguin.scheduler.store import SchedulerStore

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    workspace = tmp_path / "work"
    workspace.mkdir()
    return Layout(workspace, tmp_path / "controls")


@pytest.fixture
def job() -> ScheduledJob:
    return ScheduledJob(
        "weekly",
        "private question",
        "fake",
        "fixed",
        2,
        400,
        cron_expression="* * * * *",
    )


def test_one_owner_across_connections_and_clock_jumps(
    layout: Layout,
    job: ScheduledJob,
) -> None:
    store = SchedulerStore(layout)
    assert not store.list_jobs() and not store.history(job.id)
    assert store.claim(60) is None and not layout.directory.exists()
    store.add(job, "approved", 0)
    assert store.claim(59) is None
    with ThreadPoolExecutor(max_workers=6) as pool:
        slots = list(pool.map(lambda _: SchedulerStore(layout).claim(121), range(12)))
    [claim] = [slot for slot in slots if slot]
    [state] = store.list_jobs()
    assert state.next_due == 180
    [attempt] = store.history(job.id)
    assert attempt.due_at == 60 and attempt.claimed_at == 121
    assert job.prompt not in repr((claim, state, attempt))
    assert store.active(claim) and store.claim(3600) is None
    assert store.begin(claim, "run", "session")
    assert not store.begin(claim, "other", "other")
    assert store.finish(claim, 154, "succeeded", ready="version")
    assert not store.finish(claim, 156, "failed", reason="late_worker")
    assert store.claim(61) is None and store.claim(121) is None
    second = store.claim(7205)
    assert second.last_ready == "version"
    assert store.begin(second, "run2", "session2")
    assert store.finish(second, 7210, "failed")
    [final] = store.list_jobs()
    assert final.remaining_runs == 0 and final.pause_reason == "run_limit"
    assert final.next_due == 7260 and store.claim(7500) is None
    assert [a.run_id for a in store.history(job.id)] == ["run2", "run"]
    with pytest.raises(ValueError, match="spent"):
        store.pause(job.id, False, 7450)


@pytest.mark.parametrize("in_flight", [False, True])
def test_restart_during_reservation_or_dispatch_requires_owner_exit(
    layout: Layout, job: ScheduledJob, monkeypatch: pytest.MonkeyPatch, in_flight: bool
) -> None:
    store = SchedulerStore(layout)
    store.add(job, "approved", 0)
    claim = store.claim(60)
    if in_flight:
        assert store.begin(claim, "run", "session")
    restarted = SchedulerStore(layout)
    assert restarted.recover(10_000) == 0
    assert restarted.claim(10_000) is None
    monkeypatch.setattr("penguin.scheduler.store.owner_has_exited", lambda owner: True)
    assert restarted.recover(10_000) == 1
    assert restarted.recover(10_020) == 0
    assert not store.active(claim)
    assert not store.finish(claim, 10_040, "succeeded")
    [attempt] = store.history(job.id)
    assert attempt.status == "interrupted" and attempt.reason == "owner_exited"
    assert attempt.run_id == ("run" if in_flight else None)
    assert store.list_jobs()[0].remaining_runs == 2 - int(in_flight)
    assert restarted.claim(60) is None
    assert restarted.claim(10_050).id != claim.id


def test_revocation_takes_precedence_over_reserved_run_and_reenrollment(
    layout: Layout,
    job: ScheduledJob,
) -> None:
    store = SchedulerStore(layout)
    store.add(job, "first", 0)
    with pytest.raises(ValueError, match="already exists"):
        store.add(job, "duplicate", 0)
    claim = store.claim(60)
    store.pause(job.id, True, 60)
    assert not store.active(claim)
    store.pause(job.id, False, 130)
    assert not store.active(claim) and not store.begin(claim, "run", "session")
    assert store.finish(claim, 131, "cancelled")
    assert store.claim(179) is None
    next_slot = store.claim(180)
    assert store.begin(next_slot, "run2", "session2")
    assert store.remove(job.id) and not store.active(next_slot)
    assert not store.remove(job.id)
    with pytest.raises(ValueError, match="draining"):
        store.add(job, "new", 180)
    assert store.finish(next_slot, 185, "cancelled")
    store.add(replace(job, prompt="replacement"), "new", 188)
    assert store.list_jobs()[0].remaining_runs == job.max_runs
    assert len(store.history(job.id)) == 2
    assert not store.begin(next_slot, "stale", "session")


def test_tool_writable_directory_and_hard_link_are_rejected(
    layout: Layout,
    job: ScheduledJob,
) -> None:
    with pytest.raises(ValueError, match="outside"):
        SchedulerStore(Layout(layout.workspace, layout.workspace / "controls"))
    store = SchedulerStore(layout)
    layout.prepare()
    victim = layout.workspace / "untrusted"
    victim.write_text("private", encoding="utf-8")
    os.link(victim, store.path)
    with pytest.raises(ValueError, match="Unsafe"):
        store.add(job, "unsafe", 0)
    assert victim.read_text(encoding="utf-8") == "private"
