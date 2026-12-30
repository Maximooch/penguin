"""Serializable records for admitted agent runtimes, independent of event loops."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from penguin.multi.outcomes import ChildExecutionOutcome
from penguin.system.process_owner import local_process_owner

if TYPE_CHECKING:
    from penguin.multi.executor import AgentTask

__all__ = ["AgentRuntimeSpec", "AgentTaskRecord"]


@dataclass(frozen=True)
class AgentRuntimeSpec:
    """Stable ownership, admission identity and resolved runtime configuration."""

    runtime_id: str
    root_session_id: str
    agent_id: str
    display_name: str
    parent_agent_id: str
    parent_execution_id: str
    session_id: str | None
    request_id: str | None
    request_digest: str
    depth: int
    created_at: float
    options: dict[str, Any]
    model: dict[str, Any]
    tool_policy: tuple[str, ...] | None
    permission_policy: dict[str, Any] | None = None
    parent_session_id: str | None = None
    environment_id: str | None = None
    single_turn: bool = False
    context_window_limit: int | None = None
    directory: str | None = None
    agent_mode: str | None = None
    initial_task_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Copy the record without exposing mutable runtime state."""
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> AgentRuntimeSpec:
        """Decode a stored spec, preserving inherit versus an empty tool set."""
        options = dict(value)
        if options["tool_policy"] is not None:
            options["tool_policy"] = tuple(options["tool_policy"])
        return cls(**options)


@dataclass(frozen=True)
class AgentTaskRecord:
    """Serializable turn history. Private prompts and raw results live separately."""

    task_id: str
    agent_id: str
    runtime_id: str
    root_session_id: str
    parent_task_id: str | None
    session_id: str | None
    prompt_digest: str
    state: str
    created_at: float
    started_at: float | None
    ended_at: float | None
    outcome: ChildExecutionOutcome
    restarts_task_id: str | None = None
    execution_timeout: float | None = None
    process_owner: dict[str, Any] | None = None
    parent_turn_id: str | None = None
    environment_id: str | None = None

    @classmethod
    def snapshot(cls, task: AgentTask, runtime: AgentRuntimeSpec) -> AgentTaskRecord:
        """Record ownership from the admitted runtime, never delegated metadata."""
        return cls(
            task_id=task.task_id,
            agent_id=task.agent_id,
            runtime_id=runtime.runtime_id,
            root_session_id=runtime.root_session_id,
            parent_task_id=task.ancestors[-1] if task.ancestors else None,
            session_id=runtime.session_id,
            prompt_digest=hashlib.sha256(task.prompt.encode()).hexdigest(),
            state=task.state.value,
            created_at=task.created_at,
            started_at=task.started_at,
            ended_at=task.finished_at,
            outcome=ChildExecutionOutcome.observe(task),
            restarts_task_id=task.restarts_task_id,
            execution_timeout=task.execution_timeout,
            process_owner=local_process_owner(),
            parent_turn_id=task.parent_turn_id,
            environment_id=runtime.environment_id,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize a private history entry."""
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> AgentTaskRecord:
        """Restore a record without attempting to start work."""
        return cls(**{**value, "outcome": ChildExecutionOutcome(**value["outcome"])})
