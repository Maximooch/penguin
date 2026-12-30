"""Clock-driven tests for scheduling, recovery, ownership, delivery and pruning."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from penguin.gateway.channels import DeliveryConfig, GatewayError
from penguin.gateway.jobs import Claim, JobStore, ScheduledJob
from penguin.gateway.scheduler import SchedulerService
from penguin.utils.events import EventBus

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.gateway.dispatch import Dispatcher


@pytest.fixture
def store(project: Path, core: Any) -> JobStore:
    return JobStore(core.project_manager.storage.db_path, project)


@pytest.fixture
def heartbeat() -> ScheduledJob:
    return ScheduledJob(id="check", prompt="private-ops-prompt", interval_seconds=30)


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"cron_expression": "0 0 * * *", "interval_seconds": 1},
        {"cron_expression": "0 0 31 2 *"},
        {"cron_expression": "0 */3 * * * *"},
        {"cron_expression": "R * * * *"},
        {"cron_expression": "61 * * * *"},
        {"interval_seconds": 0},
        {"interval_seconds": -1},
        {"interval_seconds": 3, "offset_seconds": 3},
        {"interval_seconds": 60, "timeout_seconds": 0},
        {"interval_seconds": True},
        {"interval_seconds": "5"},
    ],
)
def test_invalid_schedules(extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ScheduledJob(id="test", prompt="do it", **extra)


def test_utc_cron_offsets_and_heartbeat_cadence(heartbeat: ScheduledJob) -> None:
    start = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc).timestamp()
    daily = ScheduledJob(
        id="daily", prompt="report", cron_expression="0 0 * * *", offset_seconds=45
    )
    assert daily.next_after(start) == start + 46
    assert daily.next_after(start + 20) == start + 46
    assert daily.next_after(start + 46) == start + 46 + 86400
    staggered = heartbeat.model_copy(update={"offset_seconds": 5})
    assert staggered.next_after(start) == start + 35
    assert staggered.next_after(start + 350, start + 35) == start + 365


def test_transactional_claim_and_restart(
    store: JobStore, project: Path, heartbeat: ScheduledJob
) -> None:
    store.add(heartbeat, 0)
    with pytest.raises(GatewayError, match="already exists"):
        store.add(heartbeat, 5)
    assert not store.claim(29, 1)
    assert not store.claim(30, 0)
    second = JobStore(store.database, project)
    other = JobStore(store.database, project.parent)
    assert other.entries() == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda db: db.claim(35, 1), (store, second)))
    (claim,) = results[0] + results[1]
    assert claim.job == heartbeat
    assert not second.claim(330, 1)
    assert second.entries()[0]["next_run"] == 60
    other.recover(333)
    assert second.history("check")[0]["status"] == "running"
    assert second.history("check")[0]["session_id"] == claim.session_id
    second.recover(333)
    assert store.history("check")[0]["status"] == "interrupted"
    assert store.history("check")[0]["session_id"] == claim.session_id
    (catch_up,) = second.claim(333, 2)
    assert catch_up.session_id != claim.session_id
    assert store.entries()[0]["next_run"] == 360
    second.remove("check")
    assert not store.entries()
    with pytest.raises(GatewayError, match="Unknown job"):
        store.remove("check")
    store.finish(catch_up, 340, "completed", None)
    store.finish(catch_up, 341, "failed", "DOUBLE")
    assert [r["status"] for r in second.history("check")] == [
        "succeeded",
        "interrupted",
    ]
    assert not second.claim(600, 1)


def test_repeated_crash_recovery_prunes_database_and_preserves_session_ids(
    store: JobStore, heartbeat: ScheduledJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penguin.gateway.jobs as jobs

    monkeypatch.setattr(jobs, "_KEEP_RUNS", 2)
    store.add(heartbeat, 0)
    sessions = []
    for now in range(30, 121, 30):
        (claim,) = store.claim(now, 1)
        sessions.append(claim.session_id)
        store.recover(now + 1)
    with store._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM gateway_runs").fetchone()[0] == 2
    rows = store.history(heartbeat.id)
    assert [row["session_id"] for row in rows] == sessions[-2:][::-1]
    assert all(row["status"] == "interrupted" for row in rows)


def test_jsonl_pruning_and_export_failure(
    store: JobStore, heartbeat: ScheduledJob, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penguin.gateway.jobs as jobs

    monkeypatch.setattr(jobs, "_KEEP_RUNS", 3)
    store.add(heartbeat, 0)
    for n in range(30, 151, 30):
        (claim,) = store.claim(n, 1)
        store.finish(claim, n + 1, "completed", None)
    path = store.logs / "job-check.jsonl"
    raw = path.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in raw.splitlines()]
    assert rows == list(reversed(store.history("check")))
    assert len(rows) == 3 and [row["due"] for row in rows] == [90, 120, 150]
    assert heartbeat.prompt not in raw
    monkeypatch.setattr(store, "logs", path)
    (claim,) = store.claim(180, 1)
    store.finish(claim, 185, "failed", "SIMULATED")
    assert store.history("check")[0]["error"] == "SIMULATED"


async def test_new_execution_sessions_and_metadata_only_events(
    dispatcher: Dispatcher, core: Any, store: JobStore, heartbeat: ScheduledJob
) -> None:
    now = 0
    scheduler = SchedulerService(store, dispatcher, clock=lambda: now)
    delivered, observed = [], []

    def observe(row: dict[str, Any]) -> None:
        observed.append(row)

    EventBus.get_instance().subscribe("bus.message", observe)
    dispatcher.bus.register_handler("human", delivered.append)
    assert await scheduler.add_job(heartbeat) == "check"
    assert await scheduler.list_jobs() == [heartbeat]
    assert not await scheduler.tick()
    for now in (30, 60):
        await asyncio.gather(*await scheduler.tick())
        assert not scheduler.busy
    assert len(delivered) == 2
    first, second = core.process.await_args_list
    assert first.kwargs["context"] == {"task_mode": True}
    assert first.kwargs["conversation_id"] != second.kwargs["conversation_id"]
    assert first.kwargs["conversation_id"] == delivered[0].session_id
    assert delivered[0].content == f"Reply to {heartbeat.prompt}"
    rows = store.history("check")
    assert delivered[0].metadata == {"job_id": "check", "run_id": rows[1]["run_id"]}
    assert observed[-1]["message_type"] == "gateway.job.completed"
    assert observed[-1]["content"] is None
    assert [r["status"] for r in rows] == ["succeeded"] * 2
    assert [r["delivery_status"] for r in rows] == ["delivered"] * 2
    await scheduler.remove_job(heartbeat.id)
    assert not await scheduler.list_jobs()


async def test_execution_and_delivery_errors_are_distinct_and_never_retried(
    dispatcher: Dispatcher, core: Any, store: JobStore, heartbeat: ScheduledJob
) -> None:
    now = 30
    service = SchedulerService(store, dispatcher, clock=lambda: now)
    store.add(heartbeat, 0)
    core.process.side_effect = [
        RuntimeError("do not expose provider credentials"),
        {"recoverable": True, "assistant_response": "incomplete"},
        {"assistant_response": "success"},
        {"assistant_response": "success"},
    ]
    for now in (30, 60, 90):
        await asyncio.gather(*await service.tick())
        assert not await service.tick()
    dispatcher.bus.register_handler("human", lambda _: None)
    now = 120
    await asyncio.gather(*await service.tick())
    rows = store.history("check")
    assert [
        (r["status"], r["error"], r["delivery_status"], r["delivery_error"])
        for r in rows
    ] == [
        ("succeeded", None, "delivered", None),
        ("succeeded", None, "failed", "DELIVERY_FAILED"),
        ("failed", "EXECUTION_FAILED", "not_attempted", None),
        ("failed", "RuntimeError", "not_attempted", None),
    ]
    assert "credentials" not in json.dumps(rows)
    assert core.process.await_count == 4


async def test_job_ownership_and_validation(
    dispatcher: Dispatcher,
    store: JobStore,
    heartbeat: ScheduledJob,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_WEBHOOK_URL_TEAM", raising=False)
    with pytest.raises(ValueError):
        SchedulerService(store, dispatcher, concurrency=0)
    first = SchedulerService(store, dispatcher)
    second = SchedulerService(store, dispatcher)
    with pytest.raises(GatewayError, match="registered"):
        await first.add_job(heartbeat.model_copy(update={"agent_id": "absent"}))
    callback = DeliveryConfig(channel="webhook", target="team")
    with pytest.raises(GatewayError, match="HTTPS"):
        await first.add_job(heartbeat.model_copy(update={"delivery": callback}))
    await first.start()
    try:
        await first.start()
        with pytest.raises(GatewayError, match="Another scheduler"):
            await second.start()
    finally:
        await first.stop()
    await second.start()
    await second.stop()


async def test_recovery_failure_releases_exclusive_ownership(
    dispatcher: Dispatcher, store: JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = SchedulerService(store, dispatcher)
    with monkeypatch.context() as context:

        def failed_recovery(now: float) -> None:
            raise OSError("unable to open run history")

        context.setattr(store, "recover", failed_recovery)
        with pytest.raises(OSError, match="run history"):
            await service.start()
    replacement = SchedulerService(store, dispatcher)
    await replacement.start()
    await replacement.stop()


async def test_paused_scheduler_does_not_claim_work(
    dispatcher: Dispatcher, store: JobStore, heartbeat: ScheduledJob
) -> None:
    service = SchedulerService(store, dispatcher, clock=lambda: 30)
    dispatcher.bus.register_handler("human", lambda _: None)
    store.add(heartbeat, 0)
    service.paused = True
    assert not await service.tick()
    assert not service.busy and store.history("check") == []
    assert store.entries()[0]["next_run"] == 30
    service.paused = False
    await asyncio.gather(*await service.tick())
    assert store.history("check")[0]["status"] == "succeeded"


async def test_pause_during_outbox_poll_prevents_a_new_turn(
    dispatcher: Dispatcher,
    store: JobStore,
    heartbeat: ScheduledJob,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SchedulerService(store, dispatcher, clock=lambda: 30)
    store.add(heartbeat, 0)

    def pause_during_poll(limit: int) -> list:
        service.paused = True
        return []

    monkeypatch.setattr(store, "claim_deliveries", pause_during_poll)
    assert not await service.tick()
    assert store.history("check") == []
    assert store.entries()[0]["next_run"] == 30


async def test_concurrency_timeout_and_shutdown_release(
    dispatcher: Dispatcher, core: Any, store: JobStore, heartbeat: ScheduledJob
) -> None:
    async def hang(**kw: Any) -> None:
        await asyncio.Future()

    core.process = AsyncMock(side_effect=hang)
    store.add(heartbeat.model_copy(update={"timeout_seconds": 1}), 0)
    store.add(heartbeat.model_copy(update={"id": "other"}), 0)
    scheduler = SchedulerService(store, dispatcher, clock=lambda: 30, concurrency=1)
    a, b = await asyncio.gather(scheduler.tick(), scheduler.tick())
    assert len(a + b) == 1
    assert scheduler.busy
    await asyncio.wait_for(asyncio.gather(*a, *b), 5)
    assert store.history("check")[0]["status"] == "timed_out"
    assert not dispatcher.active
    (next_task,) = await scheduler.tick()
    await asyncio.sleep(0)
    await scheduler.stop()
    assert next_task.cancelled() and not scheduler.busy
    assert not dispatcher.active
    assert store.history("other")[0]["status"] == "cancelled"


async def test_shutdown_during_database_claim(
    dispatcher: Dispatcher,
    core: Any,
    store: JobStore,
    heartbeat: ScheduledJob,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not leave a running row behind when shutdown races an off-thread claim."""
    service = SchedulerService(store, dispatcher, clock=lambda: 30)
    store.add(heartbeat, 0)
    original = store.claim
    entered, release = threading.Event(), threading.Event()

    def blocked(now: float, limit: int) -> list[Claim]:
        entered.set()
        assert release.wait(5)
        return original(now, limit)

    monkeypatch.setattr(store, "claim", blocked)
    await service.start()
    assert await asyncio.to_thread(entered.wait, 5)
    shutdown = asyncio.create_task(service.stop())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(shutdown, 5)
    assert store.history("check")[0]["status"] == "cancelled"
    core.process.assert_not_awaited()
