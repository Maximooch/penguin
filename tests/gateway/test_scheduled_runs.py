"""One durable Run per schedule occurrence, including crashes and upgrades."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from penguin.cli import daemon as cli
from penguin.gateway.channels import DeliveryConfig, WebhookAdapter
from penguin.gateway.jobs import JobStore, ScheduledJob
from penguin.gateway.run_journal import utc_time
from penguin.gateway.scheduler import SchedulerService
from penguin.project.runtime_jobs import build_runtime_job_record
from penguin.runtime import Runs
from penguin.runtime.actions import ActionJournal
from penguin.runtime.attempts import active_run
from penguin.runtime.lifecycle import LifecyclePolicy
from penguin.runtime.recovery import recovery_sweep
from penguin.tools.runtime import ToolCall
from penguin.web.run_routes import get_core, run_router
from penguin.web.services.gateway_rpc import _handle

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.gateway.dispatch import Dispatcher


@pytest.fixture
def store(project: Path, core: Any) -> JobStore:
    """Use the same ProjectStorage as the public API."""
    store = JobStore(core.project_manager.storage, project)
    store.add(
        ScheduledJob(id="ping", agent_id="qa", prompt="sensitive", interval_seconds=30),
        0,
    )
    return store


@pytest.fixture
def api(core: Any) -> TestClient:
    app = FastAPI()
    app.include_router(run_router)
    app.dependency_overrides[get_core] = lambda: core
    return TestClient(app)


def _events(store: JobStore, run_id: str) -> list[str]:
    return [event.type for event in Runs(store.storage).events(run_id)]


def test_recovered_schedule_waits_for_resolution_even_if_recreated(
    store: JobStore, api: TestClient
) -> None:
    [claim] = store.claim(30, 1)
    journal = ActionJournal(store.storage, claim.run_id)
    journal.acquire()
    op = journal.prepare(ToolCall("1", "send", {"text": "private"}, "internal"))
    journal.dispatch(op)
    reopened = JobStore(store.database, store.project)
    reopened.recover(35)
    assert reopened.entries()[0]["unresolved_actions"] == 1
    assert reopened.history("ping")[0]["unresolved_actions"] == 1
    path = f"/api/v1/runs/{claim.run_id}/completion"
    status = api.get(path).json()
    assert status["unresolved_actions"] == 1 and status["execution"] == "interrupted"
    assert not reopened.claim(60, 1)
    reopened.remove("ping")
    reopened.add(claim.job, 60)
    assert not reopened.claim(120, 1)
    Runs(store.storage).resolve_action(
        claim.run_id, op, "applied", proof="independent receipt"
    )
    assert api.get(path).json()["unresolved_actions"] == 0
    assert reopened.entries()[0]["unresolved_actions"] == 0
    [next_occurrence] = reopened.claim(120, 1)
    assert next_occurrence.run_id != claim.run_id
    assert not Runs(store.storage).actions(next_occurrence.run_id)


@pytest.mark.parametrize(
    "trigger",
    [
        "BEFORE INSERT ON gateway_runs",
        "BEFORE INSERT ON runtime_jobs",
        "BEFORE INSERT ON run_events WHEN NEW.type='run.running'",
    ],
)
def test_failed_claim_rolls_back_cadence_reservation_and_journal(
    store: JobStore, trigger: str
) -> None:
    with store._connection() as db:
        db.execute(
            f"CREATE TRIGGER fault {trigger} BEGIN SELECT RAISE(ABORT,'cut'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="cut"):
        store.claim(30, 1)
    assert store.entries()[0]["next_run"] == 30
    with store._connection() as db:
        for table in ("gateway_runs", "runtime_jobs", "run_events"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        db.execute("DROP TRIGGER fault")
    (claim,) = store.claim(30, 1)
    assert store.entries()[0]["next_run"] == 60
    assert _events(store, claim.run_id) == ["run.running"]


def test_crash_after_claim_keeps_one_identity_across_surfaces(
    store: JobStore,
    dispatcher: Dispatcher,
    core: Any,
    api: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening a second reader must not settle a live scheduler's claim."""
    (claim,) = store.claim(30, 1)
    run_id = claim.run_id
    reopened = JobStore(store.database, store.project)
    run = reopened.storage.get_runtime_job(run_id)
    assert run.kind == "scheduled_job"
    assert run.process_owner and run.agent_id == "qa"
    assert run.timeout_seconds == claim.job.timeout_seconds
    assert run.started_at == run.heartbeat_at == utc_time(30).isoformat()
    assert run.idempotency_key == f"schedule:{store.scope}:ping:{run_id}"
    assert not run.task_id and not run.result_json and not run.result_summary
    assert not reopened.claim(60, 1)
    monkeypatch.setattr("penguin.runtime.recovery.owner_has_exited", lambda _: True)
    assert recovery_sweep(reopened.storage, now=utc_time(999)).settled == 0
    assert _events(store, run_id) == ["run.running"]
    path = f"/api/v1/runs/{run_id}"
    assert api.get(path).json()["status"] == "running"

    scheduler = SchedulerService(reopened, dispatcher, clock=lambda: 35)

    async def reboot() -> None:
        await scheduler.start()
        try:
            assert not await scheduler.tick()
        finally:
            await scheduler.stop()

    asyncio.run(reboot())
    core.process.assert_not_awaited()
    assert not store.begin_delivery(claim, 36, False)
    assert store.finish(claim, 38, "completed", None) is None

    async def rpc(method: str, params: dict[str, Any]) -> Any:
        frame = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        reply, _ = await _handle(
            SimpleNamespace(scheduler=scheduler), json.dumps(frame)
        )
        return reply["result"]

    monkeypatch.setattr(cli, "rpc", rpc)
    result = CliRunner().invoke(cli.schedule_app, ["runs", "ping"])
    assert result.exit_code == 0, result.exception
    (row,) = json.loads(result.stdout)
    assert row == store.history("ping")[0]
    assert row["finished"] == 35 and row["delivery_status"] == "not_attempted"
    assert row["status"] == "interrupted"
    status = api.get(path).json()
    for key in ("run_id", "session_id", "status", "status_reason", "agent_id"):
        assert row[key] == status[key]
    assert status["session_id"] == claim.session_id
    assert api.get("/api/v1/runs?status=interrupted").json()["runs"] == [status]
    assert api.post(f"{path}/cancel").json() == status
    assert _events(store, run_id) == ["run.running", "run.interrupted"]
    assert api.get(f"{path}/evidence").json()["evidence"] == []
    assert "sensitive" not in json.dumps([status, row])
    assert not reopened.claim(59, 1)
    (next_claim,) = reopened.claim(60, 1)
    assert next_claim.run_id != run_id


@pytest.mark.parametrize("review", [False, True])
def test_crash_during_delivery_preserves_the_execution(
    store: JobStore, api: TestClient, review: bool
) -> None:
    (claim,) = store.claim(30, 1)
    expected = "pending_review" if review else "succeeded"
    assert store.begin_delivery(claim, 31, review)
    assert not store.begin_delivery(claim, 32, review)
    path = f"/api/v1/runs/{claim.run_id}"
    status = api.get(path).json()
    assert status["status"] == expected
    assert status["finished_at"] == utc_time(31).isoformat()
    assert api.post(f"{path}/cancel").json() == status
    assert not store.claim(60, 1)
    reopened = JobStore(store.database, store.project)
    reopened.recover(33)
    reopened.recover(34)
    assert store.finish(claim, 35, "completed", None) is None
    (row,) = reopened.history("ping")
    assert row["delivery_status"] == "unknown"
    assert row["delivery_error"] == "DELIVERY_INTERRUPTED"
    assert row["status"] == expected and row["finished"] == 33
    assert api.get(path).json() == status
    assert _events(store, claim.run_id) == [
        "run.running",
        f"run.{expected}",
        "delivery.pending",
        "delivery.unknown",
    ]
    assert not reopened.claim(59, 1)


async def test_cancellation_and_deadline_before_dispatch(
    dispatcher: Dispatcher, store: JobStore, core: Any
) -> None:
    scheduler = SchedulerService(store, dispatcher, clock=lambda: 30)
    (claim,) = store.claim(30, 1)
    runs = Runs(store.storage)
    assert runs.cancel(claim.run_id).status == "cancelling"
    assert not store.begin_delivery(claim, 31, False)
    await scheduler._execute(claim)
    assert runs.get(claim.run_id).status == "cancelled"
    (late,) = store.claim(60, 1)
    scheduler.clock = lambda: 60 + late.job.timeout_seconds
    await scheduler._execute(late)
    assert runs.get(late.run_id).status == "timed_out"
    assert active_run() is None
    core.process.assert_not_awaited()


async def test_live_run_heartbeat_and_cooperative_cancel(
    dispatcher: Dispatcher, store: JobStore, core: Any, api: TestClient
) -> None:
    started, drained = asyncio.Event(), asyncio.Event()
    now = 30
    runs = Runs(store.storage)

    async def blocking(**kwargs: Any) -> None:
        run_id = active_run()
        assert run_id and runs.get(run_id).session_id == kwargs["conversation_id"]
        started.set()
        try:
            await asyncio.Future()
        finally:
            drained.set()

    core.process.side_effect = blocking
    dispatcher.deliver = AsyncMock()
    scheduler = SchedulerService(
        store,
        dispatcher,
        clock=lambda: now,
        policy=LifecyclePolicy(heartbeat_seconds=0.02),
    )
    (task,) = await scheduler.tick()
    async with asyncio.timeout(5):
        await started.wait()
        (run,) = runs.list()
        now = 31
        while runs.get(run.run_id).heartbeat_at != utc_time(now).isoformat():
            await asyncio.sleep(0.01)
        path = f"/api/v1/runs/{run.run_id}/cancel"
        first = api.post(path).json()
        assert first["status"] == "cancelling"
        assert api.post(path).json() == first
        await task
    assert drained.is_set() and not dispatcher.active and not scheduler.busy
    assert active_run() is None
    dispatcher.deliver.assert_not_awaited()
    assert _events(store, run.run_id) == [
        "run.running",
        "run.cancelling",
        "run.cancelled",
    ]
    assert store.history("ping")[0]["status"] == "cancelled"
    assert not await scheduler.tick()


async def test_failed_journal_write_blocks_delivery(
    store: JobStore, dispatcher: Dispatcher, core: Any
) -> None:
    with store._connection() as db:
        db.execute(
            """CREATE TRIGGER fault BEFORE INSERT ON run_events
               WHEN NEW.type='delivery.pending'
               BEGIN SELECT RAISE(ABORT,'cut'); END"""
        )
    dispatcher.deliver = AsyncMock()
    scheduler = SchedulerService(store, dispatcher, clock=lambda: 30)
    await asyncio.gather(*await scheduler.tick())
    (row,) = store.history("ping")
    assert row["status"] == "failed" and row["delivery_status"] == "not_attempted"
    assert _events(store, row["run_id"]) == ["run.running", "run.failed"]
    assert not await scheduler.tick()
    dispatcher.deliver.assert_not_awaited()
    core.process.assert_awaited_once()


async def test_stop_during_send_never_replays_the_prompt(
    store: JobStore, dispatcher: Dispatcher, core: Any
) -> None:
    entered = asyncio.Event()

    async def blocked(*_: Any) -> None:
        (row,) = store.history("ping")
        assert (row["status"], row["delivery_status"]) == ("succeeded", "pending")
        entered.set()
        await asyncio.Future()

    dispatcher.deliver = AsyncMock(side_effect=blocked)
    scheduler = SchedulerService(store, dispatcher, clock=lambda: 30)
    await scheduler.tick()
    await asyncio.wait_for(entered.wait(), 5)
    await scheduler.stop()
    (row,) = store.history("ping")
    assert row["status"] == "succeeded" and row["delivery_status"] == "unknown"
    assert row["delivery_error"] == "DELIVERY_CANCELLED"
    restarted = SchedulerService(store, dispatcher, clock=lambda: 31)
    await restarted.start()
    try:
        assert not await restarted.tick()
    finally:
        await restarted.stop()
    core.process.assert_awaited_once()
    dispatcher.deliver.assert_awaited_once()


@pytest.mark.parametrize("channel", ["human", "channel", "webhook"])
async def test_lost_acknowledgement_keeps_an_unknown_receipt(
    store: JobStore,
    dispatcher: Dispatcher,
    core: Any,
    channel: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted = []

    async def accept(message: Any) -> None:
        accepted.append(message.session_id)
        raise ConnectionError("secret acknowledgement details")

    def relay(request: httpx.Request) -> httpx.Response:
        accepted.append(json.loads(request.content)["session_id"])
        raise httpx.ReadError("secret acknowledgement details")

    adapter = dispatcher.channels["webhook"]
    assert isinstance(adapter, WebhookAdapter)
    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(relay))
    monkeypatch.setenv("PENGUIN_WEBHOOK_URL_OPS", "https://example.test/submit")
    dispatcher.bus.register_handler("human", accept)
    dispatcher.register("ops", SimpleNamespace(send=accept))
    destination = DeliveryConfig(
        channel=channel, target=None if channel == "human" else "ops"
    )
    store.remove("ping")
    store.add(
        ScheduledJob(
            id="ping", prompt="private", interval_seconds=30, delivery=destination
        ),
        0,
    )
    scheduler = SchedulerService(store, dispatcher, clock=lambda: 30)
    try:
        await asyncio.gather(*await scheduler.tick())
        assert not await scheduler.tick()
    finally:
        await adapter.stop()
    store.recover(32)
    (row,) = store.history("ping")
    assert row["status"] == "succeeded" and not row["error"]
    assert row["delivery_status"] == "unknown"
    assert row["delivery_error"] == "DELIVERY_UNKNOWN"
    assert _events(store, row["run_id"])[-1] == "delivery.unknown"
    assert "secret" not in json.dumps(row)
    assert accepted == [row["session_id"]]
    core.process.assert_awaited_once()


def _phase_one(store: JobStore) -> None:
    """Recreate the old SCAR schema, including rows for a removed job."""
    rows = [
        ("completed", None),
        ("delivery_failed", "DELIVERY_FAILED"),
        ("failed", "provider credentials must stay private"),
        ("timed_out", None),
        ("cancelled", None),
        ("interrupted", None),
        ("running", None),
    ]
    with store._connection() as db:
        db.executescript("""
            DROP TABLE gateway_runs;
            CREATE TABLE gateway_runs (
                run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, job_id TEXT NOT NULL,
                due REAL NOT NULL, started REAL NOT NULL, finished REAL,
                session_id TEXT, status TEXT NOT NULL, error TEXT
            );
        """)
        for index, (status, error) in enumerate(rows):
            stamp = index + 1
            db.execute(
                "INSERT INTO gateway_runs VALUES (?,?,'retired',?,?,?,?,?,?)",
                (
                    f"old{index}",
                    store.scope,
                    stamp,
                    stamp,
                    None if status == "running" else stamp + 0.5,
                    f"session{index}",
                    status,
                    error,
                ),
            )


def test_concurrent_upgrade_imports_observations_once(store: JobStore) -> None:
    _phase_one(store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(
            lambda _: JobStore(store.storage, store.project), range(2)
        )
    rows = list(reversed(first.history("retired")))
    assert first.entries()[0]["next_run"] == 30
    assert [(r["status"], r["delivery_status"]) for r in rows] == [
        ("succeeded", "delivered"),
        ("succeeded", "failed"),
        ("failed", "not_attempted"),
        ("timed_out", "unknown"),
        ("cancelled", "unknown"),
        ("interrupted", "unknown"),
        ("running", "unknown"),
    ]
    assert rows[1]["delivery_error"] == "DELIVERY_FAILED"
    assert rows[2]["error"] == "UNKNOWN_ERROR"
    assert "credentials" not in json.dumps(rows)
    runs = Runs(first.storage)
    for index, row in enumerate(rows):
        uid = f"old{index}"
        assert row["run_id"] == uid
        run = runs.get(uid)
        assert run.session_id == f"session{index}"
        assert run.status == row["status"] and run.agent_id is None
        assert run.started_at == utc_time(row["started"]).isoformat()
        assert not run.heartbeat_at and not run.idempotency_key
        assert not runs.evidence(uid)
        (event,) = runs.events(uid)
        assert event.type == "run.imported" and event.status == run.status
        assert event.timestamp == run.updated_at
    second.recover(10)
    assert runs.get("old6").status == "interrupted"
    assert _events(first, "old6") == ["run.imported", "run.interrupted"]
    assert not second.claim(29, 1)
    assert len(JobStore(store.database, store.project).history("retired")) == 7
    assert _events(first, "old0") == ["run.imported"]


def test_upgrade_collision_rolls_back_rows_and_columns(store: JobStore) -> None:
    _phase_one(store)
    existing = build_runtime_job_record(
        job_id="old4", kind="runmode_task", status="running"
    )
    store.storage.upsert_runtime_job(existing)
    with pytest.raises(ValueError, match="existing Run"):
        JobStore(store.storage, store.project)
    with store._connection() as db:
        columns = {r["name"] for r in db.execute("PRAGMA table_info(gateway_runs)")}
        assert {"status", "error"} <= columns
        assert "delivery_status" not in columns
        assert db.execute("SELECT COUNT(*) FROM run_events").fetchone()[0] == 1
    assert store.storage.get_runtime_job("old4") == existing
    assert store.storage.get_runtime_job("old0") is None


def test_pruning_schedule_details_never_deletes_runs(
    store: JobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("penguin.gateway.jobs._KEEP_RUNS", 1)
    for now in (30, 60):
        (claim,) = store.claim(now, 1)
        store.finish(claim, now + 1, "failed", "EXECUTION_FAILED")
    assert len(store.history("ping")) == 1
    newest, older = Runs(store.storage).list()
    assert newest.run_id == claim.run_id
    assert _events(store, older.run_id) == ["run.running", "run.failed"]


def _exit_after_commit(database: Path, project: Path, sending: bool) -> None:
    """Crash a disposable process without releasing its scheduler lease."""
    store = JobStore(database, project)
    scheduler = SchedulerService(store, SimpleNamespace(), clock=lambda: 29)

    async def crash() -> None:
        await scheduler.start()
        (claim,) = store.claim(30, 1)
        if sending:
            assert store.begin_delivery(claim, 31, False)
        os._exit(29)

    asyncio.run(crash())


@pytest.mark.e2e
@pytest.mark.parametrize("sending", [False, True])
async def test_process_exit_releases_lease_without_redelivery(
    store: JobStore, dispatcher: Dispatcher, core: Any, sending: bool
) -> None:
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_after_commit, args=(store.database, store.project, sending)
    )
    process.start()
    try:
        await asyncio.to_thread(process.join, 30)
        assert process.exitcode == 29
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        process.close()

    (before,) = store.history("ping")
    assert before["finished"] is None
    assert recovery_sweep(store.storage, now=utc_time(999)).settled == 0
    dispatcher.deliver = AsyncMock()
    scheduler = SchedulerService(store, dispatcher, clock=lambda: 32)
    await scheduler.start()
    try:
        assert not await scheduler.tick()
        (after,) = store.history("ping")
        assert before["run_id"] == after["run_id"]
        run = Runs(store.storage).get(after["run_id"])
        assert run.status == after["status"]
        assert run.status == ("succeeded" if sending else "interrupted")
        assert after["delivery_status"] == ("unknown" if sending else "not_attempted")
    finally:
        await scheduler.stop()
    core.process.assert_not_awaited()
    dispatcher.deliver.assert_not_awaited()
