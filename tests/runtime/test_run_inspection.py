"""Public Run observations and privilege boundaries for review decisions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.project import ProjectManager
from penguin.runtime.actions import ActionJournal
from penguin.runtime.verifiers import FileCheck
from penguin.tools.runtime import ToolCall
from penguin.web.routes import get_core, router
from penguin.web.run_routes import run_router

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectManager:
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(tmp_path / "controls"))
    return ProjectManager(tmp_path / "workspace")


@pytest.fixture
def client(manager: ProjectManager) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(router)
    app.include_router(run_router)
    app.dependency_overrides[get_core] = lambda: SimpleNamespace(
        project_manager=manager
    )

    @app.middleware("http")
    async def auth(request, call_next):
        request.state.auth_method = request.headers.get("x-test-auth")
        return await call_next(request)

    with TestClient(app) as api:
        yield api


def test_public_action_pagination_resolution_and_privacy(
    manager: ProjectManager, client: TestClient
) -> None:
    task = manager.create_task("Send", "Deliver the invoice")
    manager.claim_task(task.id, owner="private-worker")
    [run] = manager.runs.list()
    journal = ActionJournal(manager.storage, run.run_id)
    journal.acquire()
    read = journal.prepare(ToolCall("0", "read", {}, "internal", effect="read"))
    journal.dispatch(read)
    journal.finish(read, status="completed")
    op = journal.prepare(
        ToolCall(
            "private-id",
            "send",
            {"recipient": "private-address"},
            "responses",
            effect="external_mutation",
        )
    )
    journal.dispatch(op)
    manager.release_task_claim(task.id, "private-worker")
    links = client.get(f"/api/v1/runs/{run.run_id}").json()["links"]
    first = client.get(links["actions"], params={"limit": 1}).json()
    assert first["actions"][0]["operation_id"] == read
    page = client.get(links["actions"], params={"offset": first["next_offset"]})
    [action] = page.json()["actions"]
    assert action["operation_id"] == op and action["state"] == "unknown"
    assert action["review_required"] and action["input_digest"]
    assert "private" not in page.text
    status = client.get(links["completion"]).json()
    assert status["execution"] == "cancelled" and status["unresolved_actions"] == 1
    query = "/api/v1/runs?needs_attention=true"
    assert client.get(query).json()["runs"][0]["run_id"] == run.run_id
    assert client.post(links["actions"]).status_code == 405
    manager.runs.resolve_action(run.run_id, op, "applied", proof="private-receipt")
    after = client.get(links["actions"])
    assert after.json()["actions"][-1]["resolution"] == "applied"
    assert "private" not in after.text
    assert client.get(query).json() == {"runs": []}
    for suffix in ("actions", "completion"):
        assert client.get(f"/api/v1/runs/missing/{suffix}").status_code == 404
    for params in ({"limit": 501}, {"offset": -1}):
        assert client.get(links["actions"], params=params).status_code == 422


def test_operator_can_inspect_current_evidence_and_approve_only_while_fresh(
    manager: ProjectManager, client: TestClient
) -> None:
    check = FileCheck(
        criterion="private criterion",
        reader="json",
        path="private.json",
        expected={"code": "private value"},
    )
    task = manager.create_task("Report", "Proof", acceptance_criteria=[check.criterion])
    path = manager.workspace_path / check.path
    path.write_text('{"code": "private value"}')
    manager.runs.approve_checks(task.id, [check])
    manager.claim_task(task.id, owner="w")
    manager.mark_task_execution_ready_for_review(task.id, claim_id="w")
    [run] = manager.runs.list()
    links = run.to_dict()["links"]
    approve = f"/api/v1/tasks/{task.id}/complete"
    for role in ("link_service", "a2a_service"):
        headers = {"x-test-auth": role}
        for endpoint in (links["completion"], links["actions"]):
            assert client.get(endpoint, headers=headers).status_code == 403
        assert client.post(approve, headers=headers).status_code == 403
    response = client.get(links["completion"])
    assert "private" not in response.text
    status = response.json()
    [proof] = status["checks"]
    assert proof["status"] == "passed" and proof["input_digest"]
    assert status["review"] == "pending" and status["acceptance"] == "verified"
    path.write_text("{}")
    assert client.get(links["completion"]).json()["acceptance"] == "stale"
    assert client.post(approve).status_code == 409
    path.write_text('{"code": "private value"}')
    assert client.post(approve).json()["status"] == "completed"
    assert client.get(links["completion"]).json()["review"] == "approved"
