"""Validated launch inputs for one authenticated HTTP or WebSocket task."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from penguin.runtime.time_limits import MAX_MINUTES
from penguin.system.session_paths import is_session_id

__all__ = ["TaskRequest", "TaskSelection", "TaskStreamRequest"]


class TaskRequest(BaseModel):
    """Public task inputs. Permissions and identity come from the server."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str = Field(min_length=1, max_length=512)
    description: str | None = Field(None, max_length=32_768)
    continuous: bool = False
    time_limit: int | None = Field(
        None, ge=1, le=MAX_MINUTES, description="Maximum active minutes."
    )
    session_id: str | None = Field(None, description="An existing local transcript.")
    conversation_id: str | None = Field(None, description="Alias for session_id.")
    directory: str | None = Field(None, min_length=1, max_length=4096)

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str) -> str:
        """A whitespace-only title cannot identify a task."""
        if not name.strip():
            raise ValueError("Expected a task name")
        return name.strip()

    @model_validator(mode="after")
    def check_identity(self) -> TaskRequest:
        """Reject every malformed or conflicting ID before selecting a store."""
        ids = [
            key for key in (self.session_id, self.conversation_id) if key is not None
        ]
        if not all(is_session_id(key) for key in ids) or len(set(ids)) > 1:
            raise ValueError("Expected one valid session ID")
        return self

    @property
    def transcript(self) -> str | None:
        """The validated canonical session ID."""
        return self.session_id or self.conversation_id


class TaskSelection(BaseModel):
    """Use an existing task without accepting arbitrary execution context."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    task_id: str = Field(min_length=1, max_length=256)
    project_id: str | None = Field(None, min_length=1, max_length=256)


class TaskStreamRequest(TaskRequest):
    """One WebSocket launch. A task ID can select only a single attempt."""

    context: TaskSelection | None = None

    @model_validator(mode="after")
    def check_selection(self) -> TaskStreamRequest:
        if self.context and self.continuous:
            raise ValueError("Cannot continuously schedule one selected task ID")
        return self
