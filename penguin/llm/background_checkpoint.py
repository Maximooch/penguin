"""Local recovery records for a single managed, native background task."""

from __future__ import annotations

import errno
import re
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from penguin.system.atomic_storage import atomic_write_text, interprocess_lock
from penguin.system.session_paths import is_indirect_path
from penguin.tools.runtime import DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS

from .contracts import stable_payload_hash

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "BackgroundCheckpoint",
    "BackgroundRecoveryError",
    "CheckpointStore",
    "Effect",
    "ToolResolution",
    "claim_checkpoint",
    "require_response_id",
    "transcript_hash",
]


class BackgroundRecoveryError(RuntimeError):
    """A safe task continuation could not be established."""


def require_response_id(value: Any) -> str:
    """Require one opaque ID before interpolating it into a provider URL."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise BackgroundRecoveryError("Invalid background response ID")
    return value


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ToolResolution(_Record):
    """An operator-verified terminal outcome for one exact tool intent."""

    name: str = Field(min_length=1)
    arguments_hash: str = Field(min_length=1)
    status: Literal["completed", "error", "cancelled"]
    output: str = Field(max_length=DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS)


class Effect(_Record):
    """Identify a provider call without persisting its arguments."""

    name: str
    arguments_hash: str
    admitted: bool = False
    outcome: ToolResolution | None = None


class BackgroundCheckpoint(_Record):
    """Only native background task checkpoints may be restored after process loss."""

    version: Literal[1] = 1
    session_id: str
    session_created_at: str
    agent_id: str
    task_id: str
    task_name: str
    prompt_id: str
    context_hash: str
    started_at: str
    model: str
    account_hash: str = ""
    policy_hash: str = ""
    max_iterations: int | None = None
    token_budget: int | None = None
    completion_phrases: list[str]
    iteration: int = Field(default=1, ge=1)
    usage: dict[str, Any] = Field(default_factory=dict)
    loop: dict[str, Any] = Field(default_factory=dict)
    billing: list[dict[str, Any]] = Field(default_factory=list)
    prior_actions: list[str] = Field(default_factory=list)
    cursor: int = Field(default=0, ge=0)
    history_hash: str = ""
    request_id: str = ""
    response_id: str | None = None
    response_hash: str | None = None
    answer_hash: str | None = None
    effects: dict[str, Effect] = Field(default_factory=dict)


def transcript_hash(session: Any, cursor: int) -> str:
    """Compare message identity and content, ignoring mutable UI and usage fields."""
    return stable_payload_hash(
        [
            (
                message.id,
                message.role,
                message.content,
                message.category.name,
                message.metadata.get("tool_calls"),
                message.metadata.get("tool_call_id"),
                message.metadata.get("tool_arguments"),
                message.metadata.get("action_type"),
            )
            for message in session.messages[:cursor]
        ]
    )


@dataclass(frozen=True, slots=True)
class CheckpointStore:
    """The local claim is separate from exported or user-editable session metadata."""

    path: Path

    def read(self) -> BackgroundCheckpoint | None:
        if is_indirect_path(self.path):
            raise BackgroundRecoveryError("Unsafe background checkpoint path")
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            return BackgroundCheckpoint.model_validate_json(data)
        except ValidationError:
            raise BackgroundRecoveryError("Invalid background checkpoint") from None

    def write(self, state: BackgroundCheckpoint) -> None:
        if is_indirect_path(self.path):
            raise BackgroundRecoveryError("Unsafe background checkpoint path")
        atomic_write_text(self.path, state.model_dump_json())

    def complete(self) -> None:
        if is_indirect_path(self.path):
            raise BackgroundRecoveryError("Unsafe background checkpoint path")
        self.path.unlink(missing_ok=True)


@contextmanager
def claim_checkpoint(manager: Any, session: Any) -> Iterator[CheckpointStore]:
    """Claim one session, releasing the lock even on an unclean process exit."""
    directory = getattr(manager, "base_path", None)
    if not isinstance(directory, Path):
        raise BackgroundRecoveryError(
            "Background task recovery needs a managed session"
        )
    root = directory / ".background-tasks"
    if is_indirect_path(root):
        raise BackgroundRecoveryError("Unsafe background checkpoint directory")
    root.mkdir(mode=0o700, exist_ok=True)
    key = stable_payload_hash(session.id)
    with ExitStack() as stack:
        try:
            stack.enter_context(interprocess_lock(root / f"{key}.lock", blocking=False))
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise BackgroundRecoveryError(
                    "A background task is already active"
                ) from exc
            raise
        yield CheckpointStore(root / f"{key}.json")
