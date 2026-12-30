"""Exercise the actual workflow HTTP router and credential middleware offline."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from penguin.web.dynamic_routes import dynamic_router
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.routes import get_core, router
from tests.multi.responses_wire import reply

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_PREFIX = "/api/v1/workflows"
_OTHER = {"X-API-Key": "other-key"}


def _app(runtime: SimpleNamespace, *, auth: bool = True) -> FastAPI:
    app = FastAPI()
    app.include_router(dynamic_router)
    app.include_router(router)
    app.dependency_overrides[get_core] = lambda: runtime.core
    if auth:
        app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    return app


@pytest.fixture
async def web(
    runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "local-key,other-key")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "fixture-secret")
    monkeypatch.setenv("LINK_API_KEY", "link-key")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(runtime)),
        base_url="http://127.0.0.1",
        headers={"X-API-Key": "local-key"},
    ) as client:
        yield client


async def _plan(h: SimpleNamespace, web: httpx.AsyncClient) -> tuple[str, str]:
    result = await web.post(
        f"{_PREFIX}/dynamic/plan", json=h.request.model_dump(mode="json")
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["status"] == "awaiting_approval"
    assert data["directory"] == str(h.repository)
    wid = data["workflow_id"]
    assert (await web.get(f"{_PREFIX}/{wid}/preview")).json() == data
    return wid, data["plan_digest"]


@pytest.mark.asyncio
async def test_credential_scope_filters_status_approval_artifacts_and_events(
    web: httpx.AsyncClient, runtime: SimpleNamespace
) -> None:
    h = runtime
    workflow, digest = await _plan(h, web)
    path = f"{_PREFIX}/{workflow}"
    for suffix in ("", "/preview", "/artifacts", "/events", "/events/stream"):
        response = await web.get(path + suffix, headers=_OTHER)
        assert response.status_code == 404, response.text
    for suffix, data in (
        ("/approve", {"plan_digest": digest}),
        ("/signal", {"signal": "cancel"}),
        ("/cancel", {}),
    ):
        response = await web.post(path + suffix, json=data, headers=_OTHER)
        assert response.status_code == 404, response.text
    listed = await web.get(f"{_PREFIX}/dynamic", headers=_OTHER)
    assert listed.json() == {"workflows": []}
    mine = (await web.get(f"{_PREFIX}/dynamic")).json()["workflows"]
    assert [item["workflow_id"] for item in mine] == [workflow]
    wrong = await web.post(path + "/approve", json={"plan_digest": "a" * 64})
    assert wrong.status_code == 409
    assert not h.wire.requests
    assert (await web.get(path)).json()["status"] == "awaiting_approval"
    cancelled = await web.post(path + "/cancel")
    assert cancelled.json()["status"] == "cancelled"
    assert not h.wire.requests


@pytest.mark.asyncio
async def test_anonymous_service_and_malformed_input_never_reach_planner(
    web: httpx.AsyncClient, runtime: SimpleNamespace
) -> None:
    h = runtime
    data = h.request.model_dump(mode="json")
    url = f"{_PREFIX}/dynamic/plan"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(h, auth=False)),
        base_url="http://127.0.0.1",
    ) as client:
        assert (await client.post(url, json=data)).status_code == 403
    assert (
        await web.post(url, headers={"X-API-Key": "link-key"}, json=data)
    ).status_code == 403
    for update in (
        {"created_by": "operator"},
        {"enabled": True},
        {"approved": True},
        {"budget": {"max_agents": "3"}},
        {"source_session_id": "../user"},
    ):
        invalid = await web.post(url, json={**data, **update})
        assert invalid.status_code == 422, invalid.text
    assert not h.planning and not h.wire.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["approve", "dynamic"])
async def test_approved_run_replay_and_completed_artifact_index(
    web: httpx.AsyncClient, runtime: SimpleNamespace, start: str
) -> None:
    h = runtime
    wid, digest = await _plan(h, web)
    path = f"{_PREFIX}/{wid}"
    pending = (await web.get(path)).json()
    for run in pending["runs"]:
        field = {"reader": "votes", "final": "priorities"}.get(
            run["step_id"], "findings"
        )
        h.wire.script[run["agent_id"]] = [reply(json.dumps({field: []}))]
    endpoint = path + "/approve" if start == "approve" else _PREFIX + "/dynamic"
    data = {"plan_digest": digest}
    if start == "dynamic":
        data["workflow_id"] = wid
    accepted = await web.post(endpoint, json=data)
    assert accepted.status_code == 200 and accepted.json()["status"] == "running"
    duplicate = await web.post(endpoint, json=data)
    assert duplicate.status_code == 409
    async with asyncio.timeout(10):
        stream = await web.get(path + "/events/stream")
    assert "text/event-stream" in stream.headers["content-type"]
    assert (
        "workflow.completed" in stream.text
        and "private instructions" not in stream.text
    )
    page = (await web.get(path + "/events")).json()
    ids = [event["sequence"] for event in page["events"]]
    assert ids == [
        int(line[4:]) for line in stream.text.splitlines() if line.startswith("id: ")
    ]
    after = await web.get(
        path + "/events/stream", headers={"Last-Event-ID": str(ids[-2])}
    )
    assert after.text.startswith(f"id: {ids[-1]}\n") and after.text.count("data: ") == 1
    invalid = await web.get(path + "/events/stream", headers={"Last-Event-ID": "-20"})
    assert invalid.status_code == 422
    assert len((await web.get(path + "/artifacts")).json()["artifacts"]) == 4
    result = (await web.get(path)).json()
    assert result["status"] == "completed" and "private instructions" not in repr(
        result
    )
    assert len(h.wire.requests) == 4


@pytest.mark.asyncio
async def test_pause_feedback_resume_and_legacy_compatibility(
    web: httpx.AsyncClient, runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = runtime
    legacy = SimpleNamespace(
        pause_workflow=AsyncMock(return_value=True),
        get_workflow_status=AsyncMock(
            return_value=SimpleNamespace(to_dict=lambda: {"status": "existing"})
        ),
    )
    monkeypatch.setattr("penguin.orchestration.get_backend", lambda **_: legacy)
    assert (await web.get(f"{_PREFIX}/ordinary")).json() == {"status": "existing"}
    assert (await web.post(f"{_PREFIX}/ordinary/pause")).json()["status"] == "ok"
    legacy.pause_workflow.assert_awaited_once_with("ordinary")
    wid, digest = await _plan(h, web)
    path = f"{_PREFIX}/{wid}"
    release = asyncio.Event()
    pending = (await web.get(path)).json()
    for run in pending["runs"]:
        field = {"reader": "votes", "final": "priorities"}.get(
            run["step_id"], "findings"
        )
        h.wire.script[run["agent_id"]] = [reply(json.dumps({field: []}), gate=release)]
    await web.post(path + "/approve", json={"plan_digest": digest})
    try:
        async with asyncio.timeout(6):
            while len(h.wire.requests) < 2:
                await asyncio.sleep(0.01)
        paused = await web.post(path + "/pause")
        assert paused.json()["status"] == "pausing"
    finally:
        release.set()
    async with asyncio.timeout(6):
        while (await web.get(path)).json()["status"] != "paused":
            await asyncio.sleep(0.01)
    feedback = await web.post(
        path + "/signal",
        json={"signal": "inject_feedback", "payload": {"feedback": "Check details"}},
    )
    assert feedback.status_code == 200
    assert (await web.post(path + "/resume")).status_code == 409
    resumed = await web.post(path + "/resume", params={"plan_digest": digest})
    assert resumed.status_code == 200
    async with asyncio.timeout(6):
        await web.get(path + "/events/stream")
    assert (await web.get(path)).json()["status"] == "completed"
    assert "Check details" in repr(h.wire.requests)
    assert len(h.wire.requests) == 4


@pytest.mark.asyncio
async def test_same_configured_credential_reopens_history_after_process_key_change(
    web: httpx.AsyncClient, runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    from penguin.orchestration.dynamic.service import DynamicWorkflowService
    from penguin.project.manager import ProjectManager

    h = runtime
    wid, _ = await _plan(h, web)
    await h.service.close()
    module = importlib.import_module("penguin.security.approval_owner")
    if hasattr(module, "_key"):
        monkeypatch.setattr(module, "_key", b"different-startup-key")
    h.core.project_manager = ProjectManager(h.manager.workspace_path)
    service = DynamicWorkflowService(h.core, limits=lambda: h.limits)
    h.core._dynamic_workflow_service = service
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(h)),
            base_url="http://127.0.0.1",
            headers={"X-API-Key": "local-key"},
        ) as fresh:
            assert (await fresh.get(f"{_PREFIX}/{wid}")).json()[
                "status"
            ] == "awaiting_approval"
            assert (
                await fresh.get(f"{_PREFIX}/{wid}", headers=_OTHER)
            ).status_code == 404
        with service.store.storage._get_connection() as db:
            stored = db.execute("SELECT * FROM dynamic_workflows").fetchone()
            assert "local-key" not in repr(tuple(stored))
            assert "fixture-secret" not in repr(tuple(stored))
    finally:
        await service.close()
