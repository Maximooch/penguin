"""Public result and scope contracts for the in-process Penguin Python API."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from penguin.llm.provider_events import public_provider_error
from penguin.project.clarification_policy import open_question
from penguin.project.models import TaskStatus
from penguin.runtime.clarification_view import public_question
from penguin.runtime.task_scope import TaskScopeError
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.session_paths import is_session_id
from penguin.system.task_cancellation import preserve_cancellation
from penguin.web.services.project_execution import bound_task
from penguin.web.services.project_payloads import (
    serialize_project_payload,
    serialize_task_payload,
)
from penguin.web.services.session_admission import SessionAdmissionError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.core import PenguinCore
    from penguin.project.models import Task
    from penguin.run_mode import RunMode

__all__ = [
    "chat_result",
    "chat_scope",
    "failure",
    "get_project",
    "get_task",
    "list_projects",
    "list_tasks",
    "run_project_task",
]

logger = logging.getLogger(__name__)
_WAITING = {"waiting_input", "needs_input", "clarification_needed"}
_QUESTION_FIELDS = {
    "question_id",
    "run_id",
    "status",
    "question",
    "phase",
    "requested_at",
    "due_at",
    "answered_at",
    "escalation_reason",
}
_SAFE_FAILURES = {
    "task_unavailable",
    "clarification_already_settled",
    "claim_lost",
    "project_unavailable",
    "scope_mismatch",
    "environment_mismatch",
    "invalid_clarification",
    "review_rejected",
    "unfinished_execution",
    "The selected clarification is no longer open",
    "Expected a nonempty answer up to 16,384 characters",
    "Invalid clarification history",
}


def failure(
    message: str, *, task_id: str | None = None, project_id: str | None = None
) -> dict[str, Any]:
    """Report a failed command without exposing exception text or execution state."""
    result: dict[str, Any] = {
        "error": message,
        "message": message,
        "status": "error",
        "completion_type": "error",
        "iterations": 0,
        "action_results": [],
    }
    if task_id:
        result["task_id"] = task_id
    if project_id:
        result["project_id"] = project_id
    return result


def _iterations(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


@contextmanager
def chat_scope(conversation_id: str | None) -> Iterator[str | None]:
    """Retain the caller's restrictions and make named chat sessions explicit."""
    inherited = get_current_execution_context() or ExecutionContext()
    active = inherited.session_id or inherited.conversation_id
    if conversation_id is not None and (
        not is_session_id(conversation_id) or (active and active != conversation_id)
    ):
        raise TaskScopeError("Invalid or conflicting conversation ID.")
    selected = conversation_id or active
    scope = replace(
        inherited,
        session_id=selected,
        conversation_id=inherited.conversation_id or selected,
        require_existing_session=inherited.require_existing_session
        or conversation_id is not None,
    )
    token = preserve_cancellation.set(True)
    try:
        with execution_context_scope(scope):
            yield selected
    finally:
        preserve_cancellation.reset(token)


def chat_result(raw: Any) -> dict[str, Any]:
    """Keep chat fields and normalize legacy one-turn replies into a stable shape."""
    if not isinstance(raw, dict):
        return {**failure("Invalid chat response."), "assistant_response": ""}
    response = dict(raw)
    status = str(raw.get("status") or ("error" if raw.get("error") else "completed"))
    if provider_error := public_provider_error(raw):
        return {
            **failure(provider_error["message"]),
            "error": provider_error,
            "status": status,
            "assistant_response": "",
            "iterations": _iterations(raw.get("iterations")),
        }
    if status in {"error", "failed"} or raw.get("error"):
        message = (
            "Conversation not found."
            if status == "session_not_found"
            else "Chat failed. Check the model and provider configuration."
        )
        result = failure(message)
        result["status"] = (
            status if status in {"error", "failed", "session_not_found"} else "error"
        )
        result["assistant_response"] = ""
        result["iterations"] = _iterations(raw.get("iterations"))
        return result
    text = raw.get("assistant_response")
    text = text if isinstance(text, str) else ""
    response["assistant_response"] = text
    response["status"] = status
    response["completion_type"] = raw.get("completion_type") or (
        "chat" if status == "completed" else status
    )
    response["iterations"] = _iterations(raw.get("iterations"))
    response["message"] = raw.get("message") or text
    response["action_results"] = list(raw.get("action_results") or [])
    return response


def _question(item: dict[str, Any]) -> dict[str, Any]:
    """Expose the question itself, excluding answers, scope fingerprints and notes."""
    data = {key: item[key] for key in _QUESTION_FIELDS if key in item}
    if not data.get("question") and isinstance(item.get("prompt"), str):
        data["question"] = item["prompt"]
    return data


def _task(task: Task) -> dict[str, Any]:
    data = serialize_task_payload(task, include_metadata=False)
    data["clarification_requests"] = [
        _question(item)
        for item in data["clarification_requests"]
        if isinstance(item, dict)
    ]
    return deepcopy(data)


async def list_projects(
    core: PenguinCore, *, status: str | None = None
) -> list[dict[str, Any]]:
    """Inspect project records without private lifecycle or contribution metadata."""
    projects = await core.project_manager.list_projects_async(status=status)
    return [
        serialize_project_payload(project, include_metadata=False)
        for project in projects
    ]


async def get_project(
    core: PenguinCore, project_id: str, *, include_tasks: bool
) -> dict[str, Any] | None:
    """Inspect one project and, if requested, its detached public task snapshots."""
    project = await core.project_manager.get_project_async(project_id)
    if project is None:
        return None
    data = serialize_project_payload(project, include_metadata=False)
    if include_tasks:
        data["tasks"] = await list_tasks(core, project_id=project_id)
    return data


async def list_tasks(
    core: PenguinCore,
    *,
    project_id: str | None = None,
    status: TaskStatus | str | None = None,
    parent_task_id: str | None = None,
) -> list[dict[str, Any]]:
    """Use the project manager's status filter and preserve task phase separately."""
    if isinstance(status, str):
        status = TaskStatus(status.strip().lower())
    elif status is not None and not isinstance(status, TaskStatus):
        raise ValueError("Expected a task status string or TaskStatus.")
    tasks = await core.project_manager.list_tasks_async(
        project_id=project_id, status=status, parent_task_id=parent_task_id
    )
    return [_task(task) for task in tasks]


async def get_task(core: PenguinCore, task_id: str) -> dict[str, Any] | None:
    """Read one persisted task without starting or approving it."""
    task = await core.project_manager.get_task_async(task_id)
    return _task(task) if task is not None else None


def _task_result(
    raw: Any, *, task_id: str | None, project_id: str | None
) -> dict[str, Any]:
    if not isinstance(raw, dict) or not isinstance(raw.get("status"), str):
        return failure("Invalid task response.", task_id=task_id, project_id=project_id)
    status = raw["status"]
    waiting = status in _WAITING or raw.get("completion_type") == "clarification_needed"
    message = raw.get("message") or raw.get("assistant_response") or ""
    result = {
        key: deepcopy(raw[key])
        for key in (
            "run_id",
            "task_name",
            "execution_time",
            "finish_status",
            "finish_summary",
            "usage",
            "recoverable",
        )
        if key in raw
    }
    result.update(
        status="waiting_input" if waiting else status,
        completion_type="clarification_needed"
        if waiting
        else raw.get("completion_type") or status,
        message=message if isinstance(message, str) else "",
        iterations=_iterations(raw.get("iterations")),
        action_results=list(raw.get("action_results") or []),
    )
    if task_id or raw.get("task_id"):
        result["task_id"] = task_id or raw["task_id"]
    if project_id or raw.get("project_id"):
        result["project_id"] = project_id or raw["project_id"]
    if provider_error := public_provider_error(raw):
        result["error"] = provider_error
        result["message"] = provider_error["message"]
    elif status in {"error", "failed"}:
        if isinstance(message, str) and message.startswith(
            "No open clarification request"
        ):
            message = "No open clarification request for this task."
        elif not isinstance(message, str) or message not in _SAFE_FAILURES:
            message = "Task execution failed."
        result["message"] = result["error"] = message
    return result


async def run_project_task(
    core: PenguinCore,
    run_mode: RunMode,
    *,
    title: str = "",
    task_id: str | None = None,
    project_id: str | None = None,
    session_id: str | None = None,
    directory: str | None = None,
    resume: bool = False,
    answer: str | None = None,
    answered_by: str | None = None,
    question_id: str | None = None,
) -> dict[str, Any]:
    """Pin identity before RunMode resolves a task and let it own the actual claim."""
    manager = core.project_manager
    title = title.strip()

    def reject(message: str) -> dict[str, Any]:
        return failure(message, task_id=task_id, project_id=project_id)

    if resume and not task_id:
        return reject("A task ID is required to resume.")
    if not task_id and not title:
        return reject("Supply an existing task title or task ID.")
    task = None
    if task_id and callable(getattr(manager, "get_task_async", None)):
        task = await manager.get_task_async(task_id)
        if task is None:
            return reject("Task not found.")
        if title and task.title.casefold() != title.casefold():
            return reject("Task title and task ID do not match.")
    elif not task_id and callable(getattr(manager, "list_tasks_async", None)):
        tasks = await manager.list_tasks_async(project_id=project_id)
        matches = [item for item in tasks if item.title.casefold() == title.casefold()]
        if not matches:
            return reject("Task not found.")
        if len(matches) != 1:
            return reject("Ambiguous task title. Supply the task ID.")
        task = matches[0]
    if task is not None:
        if project_id and project_id != task.project_id:
            return reject("Task does not belong to the selected project.")
        task_id, project_id, title = task.id, task.project_id, task.title
    project = None
    if project_id and callable(getattr(manager, "get_project_async", None)):
        project = await manager.get_project_async(project_id)
        if project is None:
            return reject("Project not found.")
    try:
        # Use the same admitted transcript, actor and writer gate as HTTP. A
        # transport-specific context would change the durable question scope.
        async with bound_task(
            core, project, session_id=session_id, directory=directory
        ):
            if resume:
                raw = await run_mode.resume_with_clarification(
                    task_id=task_id,
                    answer=answer,
                    answered_by=answered_by,
                    **({"question_id": question_id} if question_id is not None else {}),
                )
            else:
                context = {}
                if project_id:
                    context["project_id"] = project_id
                if task_id:
                    context["task_id"] = task_id
                raw = await run_mode.start(
                    name=title, description=None, context=context
                )
    except SessionAdmissionError:
        return reject("Task scope conflicts with the current caller.")
    result = _task_result(raw, task_id=task_id, project_id=project_id)
    if result["status"] == "waiting_input" and task is not None:
        latest = await manager.get_task_async(task.id)
        question = open_question(latest) if latest is not None else None
        if question and question.get("run_id") == result.get("run_id"):
            result["clarification"] = _question(public_question(question))
            result["question_id"] = question.get("question_id")
    return result
