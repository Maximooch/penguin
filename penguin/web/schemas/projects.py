"""Request bodies for persisted project and task operations."""

from __future__ import annotations

from pydantic import BaseModel, Field

from penguin.runtime.time_limits import MAX_MINUTES

__all__ = [
    "ClarificationAnswerRequest",
    "ProjectCreateRequest",
    "ProjectInitRequest",
    "ProjectRunRequest",
    "ProjectStartRequest",
    "TaskCreateRequest",
    "TaskExecutionRequest",
]


class ProjectCreateRequest(BaseModel):
    name: str
    description: str | None = None
    workspace_path: str | None = None


class ProjectInitRequest(ProjectCreateRequest):
    blueprint_path: str | None = None


class ProjectStartRequest(BaseModel):
    project_identifier: str
    continuous: bool = Field(True, strict=True)
    time_limit: int | None = Field(None, strict=True, ge=1, le=MAX_MINUTES)
    session_id: str | None = None
    directory: str | None = None


class ProjectRunRequest(BaseModel):
    spec_path: str | None = None
    markdown_content: str | None = None
    continuous: bool = Field(True, strict=True)
    time_limit: int | None = Field(None, strict=True, ge=1, le=MAX_MINUTES)
    session_id: str | None = None
    directory: str | None = None


class TaskCreateRequest(BaseModel):
    project_id: str
    title: str
    description: str | None = None
    parent_task_id: str | None = None
    priority: int | None = 1


class ClarificationAnswerRequest(BaseModel):
    answer: str
    answered_by: str | None = None
    question_id: str | None = None
    session_id: str | None = None
    directory: str | None = None


class TaskExecutionRequest(BaseModel):
    session_id: str | None = None
    directory: str | None = None
