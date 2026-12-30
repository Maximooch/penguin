"""Composition, application ownership and error contracts for task routes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from penguin.web import dependencies, project_routes, routes, task_routes
from penguin.web.services import tasks

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    app = FastAPI()
    app.state.core = SimpleNamespace(
        project_manager=SimpleNamespace(
            list_projects_async=AsyncMock(return_value=[]),
            list_tasks_async=AsyncMock(return_value=[]),
        ),
        engine=object(),
    )
    app.include_router(routes.router)
    monkeypatch.setattr(routes.router, "core", object(), raising=False)
    with TestClient(app) as browser:
        yield browser


def test_composition_preserves_imports_overrides_and_app_specific_core(
    client: TestClient,
) -> None:
    assert routes.get_core is dependencies.get_core
    assert routes.list_tasks is task_routes.list_tasks
    assert routes.get_project is project_routes.get_project
    assert client.get("/api/v1/projects").json() == {"projects": []}
    assert client.get("/api/v1/tasks").json() == {"tasks": []}
    original = client.app.state.core
    client.app.state.core = None
    assert client.get("/api/v1/projects").status_code == 503
    with pytest.raises(WebSocketDisconnect) as denied:
        with client.websocket_connect("/api/v1/tasks/stream"):
            pytest.fail("An unready app must not use a different runtime")
    assert denied.value.code == 1013
    client.app.dependency_overrides[routes.get_core] = lambda: original
    assert client.get("/api/v1/tasks").json() == {"tasks": []}
    assert original.project_manager.list_tasks_async.await_count == 2


@pytest.mark.parametrize("operation", ["execute", "clarification/resume"])
@pytest.mark.parametrize("changed", [None, SimpleNamespace(id="other")])
def test_task_never_inherits_a_replaced_or_deleted_project(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, operation: str, changed: object
) -> None:
    manager = client.app.state.core.project_manager
    manager.get_task_async = AsyncMock(
        return_value=SimpleNamespace(id="one", project_id="original")
    )
    manager.get_project_async = AsyncMock(return_value=changed)
    monkeypatch.setattr(tasks, "RunMode", lambda **k: pytest.fail("unexpected launch"))
    body = {"answer": "private"} if operation == "clarification/resume" else {}
    response = client.post(f"/api/v1/tasks/one/{operation}", json=body)
    assert response.status_code == 409
    assert response.json() == {"detail": "task_project_mismatch"}


def test_unexpected_manager_error_is_private(client: TestClient, caplog) -> None:
    manager = client.app.state.core.project_manager
    manager.list_tasks_async.side_effect = ValueError("private task and credential")
    response = client.get("/api/v1/tasks")
    assert response.status_code == 500
    assert response.json() == {"detail": "Task listing failed"}
    assert "private task" not in caplog.text
