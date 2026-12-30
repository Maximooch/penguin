"""Exercise public project/task methods with a real SQLite store and RunMode."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.web.app import PenguinAPI
from penguin.web.routes import ClarificationAnswerRequest, resume_task_clarification

if TYPE_CHECKING:
    from pathlib import Path


def _api(manager: ProjectManager, responses: Any) -> PenguinAPI:
    core = SimpleNamespace(
        project_manager=manager,
        engine=SimpleNamespace(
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
    scope = {"session_id": "session-1", "directory": str(tmp_path)}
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
        response = await resume_task_clarification(
            task.id, ClarificationAnswerRequest(**answer), core=restarted.core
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
    restarted.core.engine.run_task.assert_awaited_once()
    resumed = restarted.core.engine.run_task.await_args.kwargs["task_context"]
    assert resumed["clarification_answer"] == "operator-private-reply"
    assert resumed["task_id"] == task.id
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
