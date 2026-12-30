"""Lost owners, cancellation, competing sweepers and app lifecycle boundaries."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

import penguin.runtime.recovery as recovery
import penguin.web.services.run_recovery as service
from penguin.project import ProjectManager, TaskStatus
from penguin.project.exceptions import StorageError
from penguin.project.runtime_jobs import build_runtime_job_record
from penguin.runtime.recovery import RecoveryResult, recovery_sweep

if TYPE_CHECKING:
    from pathlib import Path

NOW = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)
OLD = (NOW - timedelta(minutes=10)).isoformat()
DEAD = {"scope": "local-test", "pid": 123}


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectManager:
    monkeypatch.setattr(recovery, "owner_has_exited", lambda owner: owner == DEAD)
    return ProjectManager(tmp_path)


def _age(manager: ProjectManager, run_id: str, *, dead: bool = True) -> None:
    with manager.storage._get_connection() as db:
        db.execute(
            "UPDATE runtime_jobs SET heartbeat_at=?, updated_at=?, started_at=?, "
            "process_owner=?, cancel_requested_at=CASE WHEN cancel_requested=1 "
            "THEN ? ELSE NULL END WHERE job_id=?",
            (OLD, OLD, OLD, json.dumps(DEAD) if dead else None, OLD, run_id),
        )
        db.commit()


@pytest.mark.parametrize(
    ("requested", "expected_run", "expected_task"),
    [
        (False, "stale", TaskStatus.FAILED),
        (True, "cancelled", TaskStatus.CANCELLED),
    ],
)
def test_competing_sweepers_settle_dead_claim_once(
    manager: ProjectManager,
    requested: bool,
    expected_run: str,
    expected_task: TaskStatus,
) -> None:
    task = manager.create_task("Abandoned", "side effects are ambiguous")
    manager.claim_task(task.id, owner="worker")
    [run] = manager.runs.list()
    if requested:
        manager.runs.cancel(run.run_id)
    _age(manager, run.run_id)
    with ThreadPoolExecutor(max_workers=4) as pool:
        sweeps = list(
            pool.map(lambda _: recovery_sweep(manager.storage, now=NOW), range(4))
        )
    assert sum(item.settled for item in sweeps) == 1
    assert sum(item.repaired for item in sweeps) == 1
    assert manager.runs.get(run.run_id).status == expected_run
    stored = manager.get_task(task.id)
    assert stored.status == expected_task
    assert stored.transition_history[-1].user_id == "recovery"
    assert [step.to_state for step in stored.transition_history] == [
        TaskStatus.RUNNING,
        expected_task,
    ]
    assert not manager.claim_task(task.id, owner="new")
    assert recovery_sweep(manager.storage, now=NOW).settled == 0


def test_timeouts_require_budget_and_ambiguous_owners_remain_untouched(
    manager: ProjectManager,
) -> None:
    limited = manager.create_task("Limited", "do not retry", budget_minutes=2)
    manager.claim_task(limited.id, owner="old-worker")
    [run] = manager.runs.list()
    _age(manager, run.run_id)
    for status in ("waiting_input", "running", "pending", "starting", "cancelling"):
        manager.upsert_runtime_job(
            build_runtime_job_record(
                job_id=status,
                kind="mcp",
                status=status,
                started_at=OLD,
                updated_at=OLD,
                process_owner=DEAD if status == "waiting_input" else None,
            )
        )
    result = recovery_sweep(manager.storage, now=NOW)
    assert result.settled == 1 and result.repaired == 1
    assert manager.runs.get(run.run_id).status == "timed_out"
    assert manager.runs.get("waiting_input").status == "waiting_input"
    assert manager.runs.get("starting").status == "starting"
    assert manager.runs.get("pending").status == "queued"
    assert manager.runs.get("running").status == "running"
    assert manager.runs.get("cancelling").status == "cancelling"
    recovery_sweep(manager.storage, now=NOW)
    assert [e.type for e in manager.runs.events("running")] == [
        "run.running",
        "recovery.skipped",
    ]


def test_sweep_rereads_after_heartbeat_race(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = manager.create_task("Race", "another worker just reported progress")
    manager.claim_task(task.id, owner="worker")
    [run] = manager.runs.list()
    _age(manager, run.run_id)
    original = recovery._recover

    def refresh(storage, run_id, policy, now):
        with storage._get_connection() as db:
            db.execute("UPDATE runtime_jobs SET heartbeat_at=?", (now.isoformat(),))
            db.commit()
        return original(storage, run_id, policy, now)

    monkeypatch.setattr(recovery, "_recover", refresh)
    assert not recovery_sweep(manager.storage, now=NOW).settled
    assert manager.runs.get(run.run_id).status == "running"
    assert manager.get_task(task.id).status == TaskStatus.RUNNING


def test_recovery_never_overwrites_new_generation_or_missing_claim(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Retry", "keep my new claim")
    manager.claim_task(task.id, owner="worker")
    [original] = manager.runs.list()
    manager.release_task_claim(task.id, "worker")
    manager.claim_task(task.id, owner="replacement")
    _age(manager, original.run_id)
    with manager.storage._get_connection() as db:
        db.execute(
            "UPDATE runtime_jobs SET status='running' WHERE job_id=?",
            (original.run_id,),
        )
        db.commit()
    result = recovery_sweep(manager.storage, now=NOW)
    assert result.settled == 1 and result.repaired == 0
    assert manager.owns_task(manager.get_task(task.id), "replacement")
    assert manager.runs.get(original.run_id).status == "stale"


@pytest.mark.parametrize("complete_proof", [True, False])
def test_successful_orphan_requires_matching_evidence_before_review(
    manager: ProjectManager, complete_proof: bool
) -> None:
    task = manager.create_task("Restore", "review my submitted execution")
    manager.claim_task(task.id, owner="worker")
    manager.mark_task_execution_ready_for_review(task.id, claim_id="worker")
    [run] = manager.runs.list()
    _age(manager, run.run_id)
    with manager.storage._get_connection() as db:
        db.execute(
            "UPDATE tasks SET status='running',phase='verify' WHERE id=?", (task.id,)
        )
        db.execute("DELETE FROM state_transitions WHERE to_state='pending_review'")
        if not complete_proof:
            db.execute("DELETE FROM task_evidence WHERE evidence_type='usage'")
        db.commit()
    assert recovery_sweep(manager.storage, now=NOW).repaired == 1
    target = TaskStatus.PENDING_REVIEW if complete_proof else TaskStatus.FAILED
    assert manager.get_task(task.id).status == target
    assert manager.runs.get(run.run_id).status == "succeeded"


def test_task_event_failure_rolls_back_recovery_and_allows_retry(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Atomic", "retry only the storage repair")
    manager.claim_task(task.id, owner="worker")
    [run] = manager.runs.list()
    _age(manager, run.run_id)
    with manager.storage._get_connection() as db:
        db.execute(
            "CREATE TRIGGER fail_recovery BEFORE INSERT ON state_transitions "
            "BEGIN SELECT RAISE(ABORT, 'unavailable'); END"
        )
    with pytest.raises(StorageError):
        recovery_sweep(manager.storage, now=NOW)
    assert manager.runs.get(run.run_id).status == "running"
    assert manager.get_task(task.id).status == TaskStatus.RUNNING
    with manager.storage._get_connection() as db:
        db.execute("DROP TRIGGER fail_recovery")
    assert recovery_sweep(manager.storage, now=NOW).repaired == 1


@pytest.mark.asyncio
async def test_startup_periodic_retry_and_shutdown_drain(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    calls = []

    def sweep(storage):
        calls.append(storage)
        if len(calls) == 1:
            raise StorageError("locked")
        started.set()
        assert release.wait(timeout=5)
        return RecoveryResult()

    monkeypatch.setattr(service, "recovery_sweep", sweep)
    worker = service.RunRecovery(manager.storage, interval=0.01)
    await worker.start()
    assert calls == [manager.storage]
    assert await asyncio.to_thread(started.wait, 3)
    shutdown = asyncio.create_task(worker.stop())
    await asyncio.sleep(0)
    assert not shutdown.done()
    release.set()
    await asyncio.wait_for(shutdown, 3)
    assert worker.worker is None and len(calls) == 2


@pytest.mark.asyncio
async def test_app_lifecycle_owns_only_its_worker(manager: ProjectManager) -> None:
    app = SimpleNamespace(state=SimpleNamespace())
    await service.start_run_recovery(app, None)
    assert not hasattr(app.state, "run_recovery")
    core = SimpleNamespace(project_manager=manager)
    await service.start_run_recovery(app, core)
    worker = app.state.run_recovery.worker
    await service.start_run_recovery(app, core)
    assert app.state.run_recovery.worker is worker
    await service.stop_run_recovery(app)
    assert worker.done() and app.state.run_recovery is None
    await service.stop_run_recovery(app)


@pytest.mark.asyncio
async def test_real_fastapi_lifespan_repairs_before_readiness_and_stops(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    import penguin.web.app as web_app
    import penguin.web.routes as routes
    import penguin.web.sse_events as sse
    from penguin.web.integrations.github_webhook import router as webhook_router

    task = manager.create_task("Crash", "startup restoration")
    manager.claim_task(task.id, owner="worker")
    [run] = manager.runs.list()
    _age(manager, run.run_id)
    monkeypatch.setattr(
        service, "recovery_sweep", lambda store: recovery_sweep(store, now=NOW)
    )
    core = SimpleNamespace(project_manager=manager)
    search = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(web_app, "_ensure_env_loaded", lambda: None)
    monkeypatch.setattr(web_app, "_rehydrate_provider_credentials", lambda _: None)
    monkeypatch.setattr(web_app, "get_or_create_core", lambda: core)
    monkeypatch.setattr(web_app, "get_file_search_service", lambda: search)
    monkeypatch.setattr(web_app, "start_vcs_watcher", lambda _: None)
    monkeypatch.setattr(web_app, "stop_vcs_watcher", AsyncMock())
    monkeypatch.setattr(
        web_app.ConnectionPoolManager, "get_instance", lambda: AsyncMock()
    )
    monkeypatch.setattr(routes.router, "core", None, raising=False)
    monkeypatch.setattr(webhook_router, "core", None, raising=False)
    monkeypatch.setattr(routes, "_setup_approval_websocket_callbacks", lambda: None)
    monkeypatch.setattr(routes, "_setup_question_event_callbacks", lambda: None)
    monkeypatch.setattr(sse, "set_core_instance", lambda _: None)
    monkeypatch.setattr(sse, "flush_runtime_event_ledger", AsyncMock())
    for name in [
        "LINK_INFERENCE_BASE_URL",
        "LINK_INFERENCE_URL",
        "LINK_PREWARM_ORIGIN",
    ]:
        monkeypatch.delenv(name, raising=False)

    app = web_app.create_app()
    async with app.router.lifespan_context(app):
        startup = getattr(app.state, "startup", None)
        if startup:
            await startup.task
            assert startup.phase == "ready"
        assert manager.runs.get(run.run_id).status == "stale"
        worker = app.state.run_recovery.worker
        assert worker and not worker.done()
    assert worker.done() and app.state.run_recovery is None
