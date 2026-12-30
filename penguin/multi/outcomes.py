"""One terminal classifier and bounded parent-facing child evidence."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from penguin.multi.executor import AgentTask

__all__ = [
    "AgentExecutionOutcome",
    "AgentState",
    "ChildExecutionOutcome",
    "ParentAggregation",
    "classify_agent_result",
]


class AgentState(Enum):
    """Execution state, independent of whether the agent admits future work."""

    QUEUED = "queued"
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"  # Retained for legacy status input.
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        """An unknown remote outcome is locally settled and must not auto-replay."""
        return self not in {self.QUEUED, self.PENDING, self.RUNNING, self.PAUSED}


@dataclass(frozen=True)
class AgentExecutionOutcome:
    """Internal execution outcome, including details for the local caller."""

    state: AgentState
    error: str | None = None
    uncertain: bool = False
    retryable: bool = False
    partial: bool = False
    diagnostic_id: str | None = None


def _safe_usage(usage: object) -> dict[str, int]:
    return {
        name: usage[name]
        for name in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_tokens",
            "cache_read_input_tokens",
            "tool_output_bytes",
        )
        if isinstance(usage, Mapping)
        and type(usage.get(name)) is int
        and usage[name] >= 0
    }


def _execution_id(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch("[a-f0-9]{32}", value):
        return value
    return None


def _diagnostic_id(error: Mapping[str, Any]) -> str | None:
    value = error.get("diagnostic_id")
    if isinstance(value, str) and re.fullmatch(
        r"(?:llm|oaoc|or|ant)_[a-f0-9]{8,32}", value
    ):
        return value
    return None


def classify_agent_result(result: Any) -> AgentExecutionOutcome:
    """Normalize returned payloads and raised errors without inferring success."""
    if isinstance(result, asyncio.CancelledError):
        return AgentExecutionOutcome(AgentState.CANCELLED, "Child execution cancelled")
    if isinstance(result, TimeoutError):
        return AgentExecutionOutcome(AgentState.TIMED_OUT, "Child execution timed out")
    if isinstance(result, BaseException):
        if isinstance(result, ConnectionError) or getattr(
            result, "outcome_uncertain", False
        ):
            return AgentExecutionOutcome(
                AgentState.UNKNOWN, "Child execution outcome uncertain", uncertain=True
            )
        return AgentExecutionOutcome(AgentState.FAILED, str(result))
    if not isinstance(result, Mapping):
        if result is None or result is False or result == "":
            return AgentExecutionOutcome(
                AgentState.UNKNOWN, "No child outcome available"
            )
        return AgentExecutionOutcome(AgentState.COMPLETED)

    status = str(result.get("status") or "").strip().lower()
    lifecycle = str(result.get("lifecycle_status") or "").strip().lower()
    error = result.get("error")
    details = error if isinstance(error, Mapping) else {}
    message = error if isinstance(error, str) else result.get("message")
    if not isinstance(message, str):
        message = None
    diagnostic = _diagnostic_id(details)
    partial = bool(
        result.get("partial")
        or result.get("finish_status") == "partial"
        or status in {"partial", "budget_limited", "max_iterations", "iteration_limit"}
        or details.get("partial_output")
    )
    if result.get("cancelled") or status in {"cancelled", "canceled"}:
        return AgentExecutionOutcome(
            AgentState.CANCELLED, message or "Child execution cancelled"
        )
    if result.get("aborted") or status in {"aborted", "stopped"}:
        return AgentExecutionOutcome(
            AgentState.ABORTED, message or "Child execution was aborted"
        )
    if result.get("timed_out") or status in {"timeout", "timed_out"}:
        return AgentExecutionOutcome(
            AgentState.TIMED_OUT, message or "Child execution timed out"
        )
    uncertain = {"disconnected", "outcome_uncertain", "interrupted"}
    if (
        result.get("outcome_uncertain")
        or details.get("outcome_uncertain")
        or status in uncertain
        or lifecycle in uncertain
        or str(details.get("lifecycle_status")) in uncertain
    ):
        return AgentExecutionOutcome(
            AgentState.UNKNOWN,
            "Child execution outcome uncertain",
            uncertain=True,
            partial=partial,
            diagnostic_id=diagnostic,
        )
    if (
        error
        or status
        in {
            "error",
            "failed",
            "failure",
            "blocked",
            "incomplete",
            "provider_error",
            "provider_recoverable_error",
            "llm_empty_response_error",
        }
        or result.get("finish_status") == "blocked"
        or lifecycle in {"failed", "incomplete"}
    ):
        return AgentExecutionOutcome(
            AgentState.FAILED,
            message or "Child execution failed",
            retryable=bool(
                result.get("recoverable")
                or details.get("retryable")
                or status == "provider_recoverable_error"
            ),
            partial=partial,
            diagnostic_id=diagnostic,
        )
    if partial:
        return AgentExecutionOutcome(
            AgentState.UNKNOWN, "Child returned partial results", partial=True
        )
    if status in {
        "ok",
        "done",
        "completed",
        "success",
        "pending_review",
        "implicit_completion",
    } or (not status and (result.get("assistant_response") or result.get("result"))):
        return AgentExecutionOutcome(AgentState.COMPLETED)
    return AgentExecutionOutcome(
        AgentState.UNKNOWN, "No terminal child outcome available"
    )


@dataclass(frozen=True)
class ChildExecutionOutcome:
    """An observation with stable identity, bounded evidence and safe diagnostics."""

    agent_id: str
    task_id: str | None
    parent_task_id: str | None
    state: str
    terminal_outcome: str | None
    lifecycle: str
    summary: str
    evidence_ref: str | None
    usage: dict[str, int]
    error: dict[str, Any] | None
    partial: bool = False

    @classmethod
    def observe(cls, task: AgentTask) -> ChildExecutionOutcome:
        """Build an internal summary. No exception or diagnostic payload is copied."""
        if task.stored_outcome is not None:
            return task.stored_outcome
        outcome = task.outcome
        result = task.raw_result
        payload = result if isinstance(result, Mapping) else {}
        content = payload.get("assistant_response") or payload.get("finish_summary")
        if content is None and isinstance(result, str):
            content = result
        if not isinstance(content, str):
            content = ""
        safe_usage = _safe_usage(payload.get("usage"))
        terminal = task.state.value if task.state.terminal else None
        lifecycle = (
            "outcome_uncertain" if outcome and outcome.uncertain else task.state.value
        )
        error = None
        if terminal and task.state != AgentState.COMPLETED:
            error = {
                "code": lifecycle,
                "retryable": bool(outcome and outcome.retryable),
                "diagnostic_id": outcome.diagnostic_id if outcome else None,
            }
        return cls(
            agent_id=task.agent_id,
            task_id=task.task_id,
            parent_task_id=task.ancestors[-1] if task.ancestors else None,
            state=task.state.value,
            terminal_outcome=terminal,
            lifecycle=lifecycle,
            summary=content[:1400],
            evidence_ref=f"agent-task:{task.task_id}" if terminal else None,
            usage=safe_usage,
            error=error,
            partial=bool(outcome and outcome.partial),
        )

    @classmethod
    def missing(cls, identifier: str) -> ChildExecutionOutcome:
        """Retain every requested identity, including unknown or deleted ones."""
        return cls(
            agent_id=identifier,
            task_id=None,
            parent_task_id=None,
            state="not_found",
            terminal_outcome="unknown",
            lifecycle="unavailable",
            summary="",
            evidence_ref=None,
            usage={},
            error={"code": "not_found"},
        )

    @classmethod
    def from_public(cls, item: object) -> ChildExecutionOutcome:
        """Rebuild a public projection from untrusted or older engine results."""
        from penguin.multi.admission import validate_agent_id

        if not isinstance(item, Mapping):
            return cls.missing("unknown")
        agent = item.get("agent_id")
        try:
            validate_agent_id(agent)
        except ValueError:
            return cls.missing("unknown")
        task_id = _execution_id(item.get("task_id"))
        if not task_id:
            return cls.missing(agent)
        try:
            state = AgentState(item.get("state"))
        except (TypeError, ValueError):
            state = AgentState.UNKNOWN
        lifecycle = state.value
        if state == AgentState.UNKNOWN and item.get("lifecycle") == "outcome_uncertain":
            lifecycle = "outcome_uncertain"
        error = None
        if state.terminal and state != AgentState.COMPLETED:
            details = item.get("error")
            if not isinstance(details, Mapping):
                details = {}
            error = {
                "code": lifecycle,
                "retryable": details.get("retryable") is True,
                "diagnostic_id": _diagnostic_id(details),
            }
        return cls(
            agent_id=agent,
            task_id=task_id,
            parent_task_id=_execution_id(item.get("parent_task_id")),
            state=state.value,
            terminal_outcome=state.value if state.terminal else None,
            lifecycle=lifecycle,
            summary="",
            evidence_ref=f"agent-task:{task_id}" if state.terminal else None,
            usage=_safe_usage(item.get("usage")),
            error=error,
            partial=item.get("partial") is True,
        )

    def to_dict(self, *, public: bool = False) -> dict[str, Any]:
        """Exclude private assistant text from transport events."""
        record = asdict(self)
        if public:
            record.pop("summary")
        return record


@dataclass(frozen=True)
class ParentAggregation:
    """Explicitly account for each observed child, including pending work."""

    children: tuple[ChildExecutionOutcome, ...]

    @classmethod
    def collect(cls, children: Iterable[ChildExecutionOutcome]) -> ParentAggregation:
        """Take a point-in-time snapshot independent of future task transitions."""
        return cls(tuple(children))

    def to_dict(self, *, public: bool = False) -> dict[str, Any]:
        """Group identities without omitting unknown or incomplete results."""
        buckets: dict[str, list[str]] = {
            "successful": [],
            "partial": [],
            "failed": [],
            "cancelled": [],
            "running": [],
            "unavailable": [],
        }
        for child in self.children:
            if child.partial:
                key = "partial"
            elif child.terminal_outcome is None:
                key = "running"
            elif child.state == "completed":
                key = "successful"
            elif child.state in {"aborted", "cancelled"}:
                key = "cancelled"
            elif child.state in {"failed", "timed_out"}:
                key = "failed"
            else:
                key = "unavailable"
            buckets[key].append(child.task_id or child.agent_id)
        return {
            **buckets,
            "complete": len(buckets["successful"]) == len(self.children),
            "settled": not buckets["running"],
            "children": [c.to_dict(public=public) for c in self.children],
        }
