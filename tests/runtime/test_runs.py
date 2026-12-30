"""Migration, atomicity, privacy and HTTP contracts for durable Run history."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.project import ProjectManager
from penguin.project.exceptions import StorageError
from penguin.project.runtime_jobs import build_runtime_job_record
from penguin.web.routes import get_core
from penguin.web.run_routes import run_router

if TYPE_CHECKING:
    from pathlib import Path

NOW = "2026-11-01T12:00:00+00:00"


def test_concurrent_schema_upgrade_preserves_legacy_attempt(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "projects.db")) as db:
        db.execute(
            """CREATE TABLE runtime_jobs (
            job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
            project_id TEXT, task_id TEXT, session_id TEXT,
            started_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT,
            cancel_requested INTEGER DEFAULT 0, cancel_reason TEXT, result_summary TEXT,
            result_json TEXT, error TEXT, metadata_json TEXT)"""
        )
        db.execute(
            "INSERT INTO runtime_jobs(job_id,kind,status,started_at,updated_at) "
            "VALUES ('legacy','mcp','completed',?,?)",
            (NOW, NOW),
        )
        db.commit()
    with ThreadPoolExecutor(max_workers=4) as workers:
        managers = list(workers.map(ProjectManager, [tmp_path] * 4))
    for manager in managers:
        run = manager.runs.get("legacy")
        assert run.status == "succeeded"
        assert run.attempt_number == 1
        assert run.parent_run_id is None
        assert manager.runs.events("legacy") == []
        assert manager.get_runtime_job("legacy").status == "completed"


def test_event_failure_rolls_back_job_write(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    with manager.storage._get_connection() as db:
        db.execute(
            "CREATE TRIGGER deny_event BEFORE INSERT ON run_events "
            "BEGIN SELECT RAISE(ABORT, 'event failed'); END"
        )
    row = build_runtime_job_record(job_id="r", status="running", kind="test")
    with pytest.raises(StorageError, match="event failed"):
        manager.upsert_runtime_job(row)
    assert not manager.runs.get("r")


@pytest.mark.parametrize("terminal", ["completed", "cancelled", "stale", "timed_out"])
def test_no_late_reopening_or_duplicate_events(tmp_path: Path, terminal: str) -> None:
    manager = ProjectManager(tmp_path)
    row = build_runtime_job_record(job_id="r", status="running", kind="test")
    manager.upsert_runtime_job(row)
    manager.upsert_runtime_job(replace(row, heartbeat_at=NOW))
    manager.upsert_runtime_job(
        replace(row, status="cancel_requested", cancel_requested=True)
    )
    manager.upsert_runtime_job(row)
    assert manager.runs.get("r").status == "cancelling"
    manager.upsert_runtime_job(replace(row, status=terminal, finished_at=NOW))
    manager.upsert_runtime_job(row)
    run = manager.runs.get("r")
    assert run.cancel_requested and run.cancel_requested_at
    assert run.status == ("succeeded" if terminal == "completed" else terminal)
    assert run.heartbeat_at == NOW
    assert [e.status for e in manager.runs.events("r")] == [
        "running",
        "cancelling",
        run.status,
    ]


def test_http_projection_filters_and_pages_without_replaying_secrets(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    row = build_runtime_job_record(
        kind="task_execution",
        job_id="current",
        status="running",
        project_id="project",
        task_id="task",
        session_id="session",
        agent_id="default",
        attempt_number=2,
        parent_run_id="previous",
        environment_id="env1",
        heartbeat_at=NOW,
        idempotency_key="trigger:42",
        process_owner={"scope": "private-host", "pid": 999},
        claim_id="private-claim",
        result={"message": "private-model-reply"},
        metadata={"prompt": "private-prompt"},
        cancel_reason="private-cancel-reason",
        error="private-internal-error",
    )
    manager.upsert_runtime_job(row)
    manager.upsert_runtime_job(replace(row, status="completed"))
    for status in ["waiting_input", "pending_review"]:
        manager.upsert_runtime_job(
            build_runtime_job_record(job_id=status, kind="mcp", status=status)
        )
    app = FastAPI()
    app.include_router(run_router)
    app.dependency_overrides[get_core] = lambda: SimpleNamespace(
        project_manager=manager
    )
    with TestClient(app) as client:
        base = "/api/v1/runs"
        payload = client.get(f"{base}/current").json()
        assert payload["id"] == payload["run_id"] == "current"
        assert payload["status"] == "succeeded"
        assert payload["environment_id"] == "env1"
        assert payload["attempt_number"] == 2
        assert payload["parent_run_id"] == "previous"
        assert payload["heartbeat_at"] == NOW
        assert payload["idempotency_key"] == "trigger:42"
        for query in ["task_id=task", "project_id=project", "status=succeeded"]:
            assert client.get(f"{base}?limit=1&{query}").json() == {"runs": [payload]}
        for status in ["waiting_input", "pending_review"]:
            assert client.get(f"{base}/{status}").json()["status"] == status
        assert client.get(f"{base}?project_id=missing&task_id=task").json() == {
            "runs": []
        }
        url = payload["links"]["events"]
        first = client.get(url, params={"limit": 1}).json()
        assert first["events"][0]["type"] == "run.running"
        second = client.get(url, params={"after": first["next_after"]}).json()
        assert [e["type"] for e in second["events"]] == ["run.succeeded"]
        assert second["next_after"] > first["next_after"]
        empty = client.get(url, params={"after": second["next_after"]}).json()
        assert empty == {"events": [], "next_after": second["next_after"]}
        assert client.get(f"{base}/missing").status_code == 404
        assert client.get(f"{base}/missing/events").status_code == 404
        assert client.get(f"{base}?limit=501").status_code == 422
        assert client.get(f"{url}?after=-1").status_code == 422
        text = json.dumps([payload, first, second])
        assert (
            "private-" not in text and "job_id" not in text and "metadata" not in text
        )


def test_unavailable_or_service_scoped_core_cannot_read_runs(tmp_path: Path) -> None:
    app = FastAPI()
    app.include_router(run_router)
    core = SimpleNamespace(project_manager=None)
    app.dependency_overrides[get_core] = lambda: core

    @app.middleware("http")
    async def auth(request, call_next):
        request.state.auth_method = request.headers.get("x-test-auth")
        return await call_next(request)

    with TestClient(app) as client:
        assert client.get("/api/v1/runs").status_code == 503
        core.project_manager = ProjectManager(tmp_path)
        for role in ["link_service", "a2a_service"]:
            response = client.get("/api/v1/runs", headers={"x-test-auth": role})
            assert response.status_code == 403
