"""Independent recipient state across the two sides of the send boundary."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import sqlite3
from typing import TYPE_CHECKING, Any, NoReturn
from unittest.mock import AsyncMock

import pytest

from penguin.gateway.channels import DeliveryConfig, ScheduledResult
from penguin.gateway.jobs import JobStore, ScheduledJob
from penguin.gateway.scheduler import SchedulerService
from penguin.runtime import Runs

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.gateway.dispatch import Dispatcher
    from penguin.gateway.jobs import Claim


@pytest.fixture
def store(project: Path, core: Any) -> JobStore:
    """Use real scheduling state and a private result."""
    jobs = JobStore(core.project_manager.storage, project)
    jobs.add(ScheduledJob(id="a", prompt="private work", interval_seconds=60), 0)
    return jobs


def _result(claim: Claim) -> ScheduledResult:
    return ScheduledResult(
        session_id=claim.session_id,
        run_id=claim.run_id,
        agent_id=claim.job.agent_id,
        text="private output",
        review_required=True,
    )


def _recipient(project: Path, message: str) -> None:
    with (project / "deliveries").open("a", encoding="utf-8") as log:
        log.write(message + "\n")
        log.flush()
        os.fsync(log.fileno())


def _exit(database: Path, project: Path, sending: bool) -> NoReturn:
    store = JobStore(database, project)
    [claim] = store.claim(60, 1)
    ticket = store.queue_result(claim, 61, _result(claim))
    if sending:
        message, _ = store.before_send(ticket, 62)
        _recipient(project, message.text)
    os._exit(43)


@pytest.mark.e2e
@pytest.mark.parametrize("sending", [False, True])
async def test_restart_sends_only_an_unsent_result_without_model_work(
    store: JobStore, dispatcher: Dispatcher, core: Any, sending: bool
) -> None:
    process = multiprocessing.get_context("spawn").Process(
        target=_exit, args=(store.database, store.project, sending)
    )
    process.start()
    try:
        await asyncio.to_thread(process.join, 45)
        assert process.exitcode == 43
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        process.close()

    [row] = store.history("a")
    assert row["status"] == "pending_review" and row["delivery_status"] == "pending"
    assert "private" not in json.dumps(row)
    # Removing future ticks does not lose the already committed result.
    store.remove("a")
    dispatcher.bus.register_handler(
        "human", lambda event: _recipient(store.project, event.content)
    )
    for _ in range(2):
        scheduler = SchedulerService(
            JobStore(store.database, store.project), dispatcher, clock=lambda: 63
        )
        scheduler.paused = True
        await scheduler.start()
        try:
            assert not await scheduler.tick()
            scheduler.paused = False
            await asyncio.gather(*await scheduler.tick())
            assert not await scheduler.tick()
        finally:
            await scheduler.stop()

    [settled] = store.history("a")
    assert settled["run_id"] == row["run_id"]
    assert settled["status"] == "pending_review"
    assert settled["delivery_status"] == ("unknown" if sending else "delivered")
    assert (store.project / "deliveries").read_text().splitlines() == ["private output"]
    core.process.assert_not_awaited()
    with store._connection() as db:
        assert not db.execute("SELECT * FROM gateway_outbox").fetchall()
    events = Runs(store.storage).events(row["run_id"])
    assert [e.type for e in events].count("delivery.dispatching") == 1
    assert "private" not in repr(events)


def test_outbox_failure_rolls_back_result_and_new_owner_fences_old_send(
    store: JobStore,
) -> None:
    [claim] = store.claim(60, 1)
    with store._connection() as db:
        db.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON gateway_outbox "
            "BEGIN SELECT RAISE(ABORT,'full'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="full"):
        store.queue_result(claim, 61, _result(claim))
    assert store.history("a")[0]["status"] == "running"
    assert store.history("a")[0]["delivery_status"] == "not_attempted"
    with store._connection() as db:
        db.execute("DROP TRIGGER refuse")
    old = store.queue_result(claim, 61, _result(claim))
    assert old and not store.claim_deliveries(1)
    assert not store.queue_result(claim, 61, _result(claim))
    other = JobStore(store.database, store.project.parent)
    other.recover(62)
    assert not other.claim_deliveries(1) and not other.before_send(old, 63)
    store.recover(62)
    [fresh] = store.claim_deliveries(1)
    assert fresh.token != old.token
    assert not store.before_send(old, 63)
    assert not store.finish(old, 63, "completed", None)
    assert not store.finish(claim, 63, "completed", None)
    assert not store.finish(fresh, 63, "cancelled", None)
    [final] = store.claim_deliveries(1)
    assert store.before_send(final, 64)
    assert not store.before_send(final, 64)
    assert not store.finish(fresh, 64, "completed", None)
    assert store.finish(final, 65, "completed", None) == "completed"
    assert store.history("a")[0]["delivery_status"] == "delivered"


@pytest.mark.parametrize("change", ["destination", "payload", "removed"])
async def test_changed_recipient_or_corrupt_payload_is_not_dispatched(
    store: JobStore,
    dispatcher: Dispatcher,
    core: Any,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_WEBHOOK_URL_ALERT", "https://old.invalid/private")
    store.remove("a")
    store.add(
        ScheduledJob(
            id="b",
            prompt="private",
            interval_seconds=60,
            delivery=DeliveryConfig(channel="webhook", target="alert"),
        ),
        0,
    )
    [claim] = store.claim(60, 1)
    assert store.queue_result(claim, 61, _result(claim))
    if change == "payload":
        with store._connection() as db:
            db.execute("UPDATE gateway_outbox SET message='{}'")
    elif change == "removed":
        monkeypatch.delenv("PENGUIN_WEBHOOK_URL_ALERT")
    else:
        monkeypatch.setenv("PENGUIN_WEBHOOK_URL_ALERT", "https://new.invalid/private")
    store.recover(62)
    dispatcher.deliver = AsyncMock()
    service = SchedulerService(store, dispatcher, clock=lambda: 63)
    await asyncio.gather(*await service.tick())
    assert not await service.tick()
    [row] = store.history("b")
    assert row["status"] == "pending_review"
    assert row["delivery_status"] == "failed"
    assert row["delivery_error"] == "DELIVERY_CHANGED"
    dispatcher.deliver.assert_not_awaited()
    core.process.assert_not_awaited()
