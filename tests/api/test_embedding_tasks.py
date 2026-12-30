"""Exercise public project/task methods with a real SQLite store and RunMode."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.session_manager import SessionManager
from penguin.system.state import Session
from penguin.web.app import PenguinAPI
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.routes import (
    ClarificationAnswerRequest,
    get_core,
    resume_task_clarification,
    router,
)

if TYPE_CHECKING:
    from pathlib import Path


def _api(manager: ProjectManager, responses: Any) -> PenguinAPI:
    sessions = SessionManager(
        str(manager.workspace_path / "sessions"), auto_save_interval=0
    )

    def conversation_manager(actor: str) -> Any:
        view = SimpleNamespace(session=Session(id="scratch"))

        def load(target: str, *, require_existing_session: bool) -> bool:
            assert require_existing_session
            view.session = sessions.read_session(target, refresh=True).session
            return view.session is not None

        view.load = load
        return SimpleNamespace(conversation=view)

    def prime(actor: str, view: Any) -> None:
        current = get_current_execution_context()
        assert current is not None
        target = view.conversation.session.id
        assert get_session_request_gate(core, target).locked()
        if current.session_id:
            assert current.session_id == current.conversation_id == target
            assert current.agent_id == actor
            assert current.require_existing_session
        core.admissions.append((current, approval_owner()))

    core = SimpleNamespace(
        project_manager=manager,
        runtime_config=SimpleNamespace(project_root=manager.workspace_path),
        conversation_manager=SimpleNamespace(session_manager=sessions),
        admissions=[],
        engine=SimpleNamespace(
            get_conversation_manager=conversation_manager,
            prime_scoped_conversation_manager=prime,
            default_agent_id="default",
            settings=SimpleNamespace(streaming_default=False),
            run_task=AsyncMock(side_effect=responses),
        ),
        _interrupted=False,
        emit_ui_event=AsyncMock(),
        emit_event=AsyncMock(),
        _handle_stream_chunk=AsyncMock(),
        finalize_streaming_message=Mock(return_value=None),
    )
    return PenguinAPI(core)


def _save_session(api: PenguinAPI, name: str = "session-1") -> None:
    root = str(api.core.project_manager.workspace_path)
    session = Session(
        id=name,
        metadata={
            "agent_id": "default",
            "agent_mode": "build",
            "directory": root,
            "execution_allowed_roots": [root],
        },
    )
    assert api.core.conversation_manager.session_manager.save_session(session)


def _waiting(question: str = "Which format?") -> dict[str, Any]:
    return {
        "status": "waiting_input",
        "question": question,
        "assistant_response": "private-provider-preamble",
        "iterations": 2,
        "execution_time": 1.5,
        "usage": {"input_tokens": 4},
    }


def _finished() -> dict[str, Any]:
    return {
        "status": "pending_review",
        "assistant_response": "Implementation ready.",
        "iterations": 3,
        "finish_status": "done",
    }


@pytest.mark.asyncio
async def test_inspection_preserves_status_phase_filters_and_hides_runtime_metadata(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Projection", "Task views")
    parent = manager.create_task("Build", "Build this", project.id)
    child = manager.create_task(
        "Test", "Run suite", project.id, parent_task_id=parent.id
    )
    other = manager.create_project("Other", "Keep separate")
    manager.create_task("Build", "Other task", other.id)
    api = _api(manager, [])
    projects = await api.list_projects(status="active")
    assert {item["id"] for item in projects} == {project.id, other.id}
    assert all("metadata" not in item for item in projects)
    detail = await api.get_project(project.id, include_tasks=True)
    assert detail and {item["id"] for item in detail["tasks"]} == {parent.id, child.id}
    assert await api.get_project("missing") is None
    assert await api.get_task("missing") is None
    assert not await api.list_tasks(project_id=project.id, status=TaskStatus.COMPLETED)
    [row] = await api.list_tasks(status=" ACTIVE ", parent_task_id=parent.id)
    assert row["id"] == child.id and row["status"] == "active"
    assert row["phase"] == child.phase.value
    assert "metadata" not in row
    row["tags"].append("mutated")
    assert "mutated" not in (await api.get_task(child.id))["tags"]
    with pytest.raises(ValueError):
        await api.list_tasks(status="not-a-status")
    ambiguous = await api.run_task("build")
    assert ambiguous["status"] == "error" and "Ambiguous" in ambiguous["message"]
    mismatch = await api.run_task(task_id=parent.id, project_id=other.id)
    assert mismatch["status"] == "error"
    assert (await api.run_task("wrong name", task_id=parent.id))["status"] == "error"
    assert (await api.run_task(task_id="missing"))["status"] == "error"
    assert (await api.run_task("missing", project_id=project.id))["status"] == "error"
    api.core.engine.run_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route_resume", [False, True])
async def test_wait_then_answer_in_original_scope_after_restarting_core(
    tmp_path: Path, route_resume: bool
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Release", "Choose format")
    task = manager.create_task("Package", "Build archive", project.id)
    api = _api(manager, [_waiting()])
    _save_session(api)
    scope = {"session_id": "session-1", "directory": str(tmp_path)}
    owner = "preauthorized-caller" if route_resume else None
    with approval_owner_scope(owner):
        waiting = await api.run_task(
            "package", max_iterations=4, project_id=project.id, **scope
        )
    assert waiting["status"] == "waiting_input"
    assert waiting["completion_type"] == "clarification_needed"
    assert waiting["task_id"] == task.id and waiting["project_id"] == project.id
    assert waiting["iterations"] == 2 and waiting["message"] == "Which format?"
    assert waiting["question_id"] == waiting["clarification"]["question_id"]
    assert waiting["run_id"] == waiting["clarification"]["run_id"]
    assert "private-provider-preamble" not in json.dumps(waiting)
    assert api.core.engine.run_task.await_args.kwargs["max_iterations"] == 4
    restarted = _api(ProjectManager(tmp_path), [_finished()])
    with approval_owner_scope(owner):
        prior = await restarted.get_task(task.id)
    assert prior["clarification_requests"][0]["question"] == "Which format?"
    assert "scope" not in json.dumps(prior)
    refused = await restarted.resume_with_clarification(
        task.id, "ZIP", question_id="wrong", **scope
    )
    assert refused["status"] == "error" and refused["iterations"] == 0
    assert refused["task_id"] == task.id and "no longer open" in refused["message"]
    assert (await restarted.resume_with_clarification(task.id, " ", **scope))[
        "status"
    ] == "error"
    with execution_context_scope(ExecutionContext(session_id="different")):
        conflict = await restarted.resume_with_clarification(task.id, "ZIP", **scope)
        assert conflict["status"] == "error"
    refused = await restarted.resume_with_clarification(
        task.id, "ZIP", session_id="different", directory=str(tmp_path)
    )
    assert refused["status"] in {"failed", "error"}
    restarted.core.engine.run_task.assert_not_awaited()
    assert (await restarted.get_task(task.id))["clarification_requests"][0][
        "status"
    ] == "open"
    answer = dict(
        answer="operator-private-reply",
        answered_by="human",
        question_id=waiting["question_id"],
        **scope,
    )
    if route_resume:
        request = ClarificationAnswerRequest(**answer)
        with pytest.raises(HTTPException) as denied:
            await resume_task_clarification(task.id, request, core=restarted.core)
        assert denied.value.status_code == 409
        restarted.core.engine.run_task.assert_not_awaited()
        with approval_owner_scope(owner):
            response = await resume_task_clarification(
                task.id, request, core=restarted.core
            )
        result = response["result"]
        assert response["task_id"] == task.id
    else:
        result = await restarted.resume_with_clarification(task.id, **answer)
        assert result["task_id"] == task.id
        assert result["project_id"] == project.id
        assert "operator-private-reply" not in json.dumps(result)
    assert result["run_id"] == waiting["run_id"]
    assert result["iterations"] == 3
    assert result["status"] == "pending_review"
    assert result["completion_type"] == "pending_review"
    assert result["message"] == "Implementation ready."
    [(before, first_owner)] = api.core.admissions
    [(after, second_owner)] = restarted.core.admissions
    assert first_owner == second_owner == owner
    assert before.agent_mode == after.agent_mode == "build"
    assert before.allowed_roots == after.allowed_roots == (str(tmp_path),)
    assert before.request_id != after.request_id
    restarted.core.engine.run_task.assert_awaited_once()
    resumed = restarted.core.engine.run_task.await_args.kwargs["task_context"]
    assert resumed["clarification_answer"] == "operator-private-reply"
    assert resumed["task_id"] == task.id
    assert resumed["internal_prompt"] is True
    assert "operator-private-reply" not in json.dumps(resumed["metadata"])
    assert not restarted.core.engine.run_task.await_args.kwargs["enable_events"]
    for runtime in (api, restarted):
        events = str(runtime.core.emit_ui_event.await_args_list)
        assert "operator-private-reply" not in events
        assert "Which format?" not in events
        assert "_audience" not in events
    latest = await restarted.get_task(task.id)
    assert latest["status"] != "completed"
    assert latest["clarification_requests"][0]["status"] == "answered"
    assert "operator-private-reply" not in json.dumps(latest)
    duplicate = await restarted.resume_with_clarification(task.id, "Again", **scope)
    assert duplicate["status"] == "error" and "No open" in duplicate["message"]
    restarted.core.engine.run_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_one_concurrent_reply_advances_the_claim(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Race", "Only answer once")
    first = _api(manager, [_waiting()])
    waiting = await first.run_task(task_id=task.id)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def reply(**_: Any) -> dict[str, Any]:
        entered.set()
        await finish.wait()
        return _finished()

    second = _api(ProjectManager(tmp_path), reply)
    third = _api(ProjectManager(tmp_path), reply)

    async def resume(api: PenguinAPI, text: str) -> dict[str, Any]:
        return await api.resume_with_clarification(
            task.id, text, question_id=waiting["question_id"]
        )

    tasks = [
        asyncio.create_task(resume(second, "A")),
        asyncio.create_task(resume(third, "B")),
    ]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        done, _ = await asyncio.wait(
            tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        assert len(done) == 1
        assert next(iter(done)).result()["status"] in {"error", "failed"}
    finally:
        finish.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert sum(item["status"] == "pending_review" for item in results) == 1
    assert (
        second.core.engine.run_task.await_count + third.core.engine.run_task.await_count
        == 1
    )
    assert len(manager.runs.list()) == 1


@pytest.mark.asyncio
async def test_task_exceptions_are_safe_and_cancellation_propagates(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Error", "Failure")
    api = _api(manager, [])
    manager.get_task_async = AsyncMock(side_effect=ValueError("private-storage-detail"))
    for response in (
        await api.run_task(task_id=task.id),
        await api.resume_with_clarification(task.id, "answer"),
    ):
        assert response["message"] == response["error"]
        assert response["status"] == response["completion_type"] == "error"
        assert response["iterations"] == 0 and response["task_id"] == task.id
        assert "private-storage-detail" not in str(response)
    manager.get_task_async = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await api.run_task(task_id=task.id)


def _authenticated_app(api: PenguinAPI, task_id: str) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    app.include_router(router)
    app.dependency_overrides[get_core] = lambda: api.core

    @app.post("/embedded-task")
    async def start_embedded_task() -> dict[str, Any]:
        # A trusted host already authenticated the caller. It supplies only the
        # task and transcript to the SDK, never client-authored identity data.
        return await api.run_task(task_id=task_id, session_id="session-1")

    return app


@pytest.mark.asyncio
async def test_verified_credential_crosses_sdk_to_http_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "first-secret,other-secret")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "test-profile-signing-secret")
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Release", "Package")
    task = manager.create_task("Package", "Build", project.id)
    api = _api(manager, [_waiting()])
    _save_session(api)
    _save_session(api, "other-session")
    first = {"X-API-Key": "first-secret"}
    second = {"X-API-Key": "other-secret"}
    path = f"/api/v1/tasks/{task.id}/clarification/resume"

    async with AsyncClient(
        transport=ASGITransport(app=_authenticated_app(api, task.id)),
        base_url="http://localhost",
    ) as client:
        response = await client.post("/embedded-task", headers=first)
    assert response.status_code == 200
    pending = response.json()
    assert pending["status"] == "waiting_input"
    [(initial, owner)] = api.core.admissions
    assert owner and "first-secret" not in owner
    assert approval_owner() is None
    assert get_current_execution_context() is None
    api.core.conversation_manager.session_manager.close()

    restarted = _api(ProjectManager(tmp_path), [_finished()])
    reply = {
        "answer": "operator-private-reply",
        "answered_by": "human",
        "question_id": pending["question_id"],
        "session_id": "session-1",
    }
    async with AsyncClient(
        transport=ASGITransport(app=_authenticated_app(restarted, task.id)),
        base_url="http://localhost",
    ) as client:
        assert (await client.post(path, json=reply)).status_code == 401
        inspections = (
            f"/api/v1/tasks/{task.id}",
            f"/api/v1/tasks?project_id={project.id}",
            f"/api/v1/projects/{project.id}",
        )
        for endpoint in inspections:
            original = await client.get(endpoint, headers=first)
            other = await client.get(endpoint, headers=second)
            assert original.status_code == other.status_code == 200
            assert "Which format?" in original.text
            assert "Which format?" not in other.text
            assert pending["question_id"] in other.text
            assert "_audience" not in original.text + other.text
            assert owner not in original.text + other.text
        assert "Which format?" not in json.dumps(await restarted.get_task(task.id))
        for headers, changes, code in [
            (second, {}, 409),
            (first, {"session_id": "other-session"}, 409),
            (first, {"session_id": "missing"}, 404),
            (first, {"directory": str(tmp_path.parent)}, 422),
        ]:
            refused = await client.post(
                path, headers=headers, json={**reply, **changes}
            )
            assert refused.status_code == code, refused.text
        child = tmp_path / "other"
        child.mkdir()
        for restriction, code in (
            (ExecutionContext(agent_id="other"), 409),
            (ExecutionContext(agent_mode="plan"), 409),
            (ExecutionContext(approval_policy={"ask": "always"}), 409),
            (ExecutionContext(permission_mode="restricted"), 409),
            (ExecutionContext(subagents_enabled=False), 409),
            (ExecutionContext(allowed_roots=(str(child),)), 403),
        ):
            with execution_context_scope(restriction):
                refused = await client.post(path, headers=first, json=reply)
            assert refused.status_code == code
        restarted.core.engine.run_task.assert_not_awaited()
        assert not restarted.core.admissions
        assert (await restarted.get_task(task.id))["clarification_requests"][0][
            "status"
        ] == "open"
        accepted = await client.post(path, headers=first, json=reply)
        assert accepted.status_code == 200, accepted.text
        result = accepted.json()["result"]
        assert result["run_id"] == pending["run_id"]
        assert result["status"] == "pending_review"
        assert "operator-private-reply" not in accepted.text
        assert "_audience" not in accepted.text
        for endpoint in inspections:
            visible = await client.get(endpoint, headers=first)
            other = await client.get(endpoint, headers=second)
            assert "operator-private-reply" not in visible.text + other.text
            assert "Which format?" not in other.text
            assert "answered" in other.text
        restarted.core.engine.run_task.assert_awaited_once()
        [(resumed, current_owner)] = restarted.core.admissions
        assert current_owner == owner
        assert resumed.agent_id == initial.agent_id == "default"
        assert resumed.agent_mode == initial.agent_mode == "build"
        assert resumed.allowed_roots == initial.allowed_roots == (str(tmp_path),)
        assert resumed.request_id != initial.request_id
        assert approval_owner() is None
        assert get_current_execution_context() is None
    restarted.core.conversation_manager.session_manager.close()


@pytest.mark.asyncio
async def test_sdk_scope_validates_before_claim_or_engine_execution(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Scoped", "Restricted")
    api = _api(manager, [_waiting()])
    _save_session(api)
    child = tmp_path / "child"
    child.mkdir()
    selected = {"session_id": "session-1"}
    for scope, arguments in (
        (ExecutionContext(), {"session_id": ""}),
        (ExecutionContext(), {"session_id": "missing"}),
        (ExecutionContext(), {"session_id": "../session-1"}),
        (ExecutionContext(), {**selected, "directory": str(child)}),
        (ExecutionContext(), {"directory": str(tmp_path.parent)}),
        (ExecutionContext(agent_id="other"), selected),
        (ExecutionContext(agent_mode="plan"), selected),
        (ExecutionContext(project_root=str(child)), selected),
        (ExecutionContext(allowed_roots=(str(child),)), selected),
        (
            ExecutionContext(session_id="unrelated", conversation_id="session-1"),
            selected,
        ),
        (ExecutionContext(require_existing_session=True), {}),
    ):
        with execution_context_scope(scope):
            refused = await api.run_task(task_id=task.id, **arguments)
            assert get_current_execution_context() is scope
        assert refused["status"] == "error"
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE
    assert not manager.runs.list()
    assert not api.core.admissions
    api.core.engine.run_task.assert_not_awaited()
