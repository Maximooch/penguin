"""Allowlisted operational diagnostics for subagent work."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from penguin.multi.outcomes import ChildExecutionOutcome
from penguin.multi.policy import SUBAGENT_TOOL_NAMES
from penguin.multi.progress import execution_ids

if TYPE_CHECKING:
    from penguin.multi.executor import AgentTask
    from penguin.multi.outcomes import ParentAggregation

__all__ = [
    "ChildAttempts",
    "ChildMetrics",
    "log_subagent_event",
    "observe_provider_attempt",
    "private_tool_diagnostics",
]

logger = logging.getLogger(__name__)


def private_tool_diagnostics(tool_name: str) -> bool:
    """Keep assignment, delegated tool arguments and evidence out of log previews."""
    from penguin.multi.executor import current_agent_task

    return (
        tool_name in SUBAGENT_TOOL_NAMES
        or tool_name in {
            "ordered_tool_batch",
            "memory_search",
            "reindex_workspace",
            "add_summary_note",
            "add_declarative_note",
        }
        or current_agent_task() is not None
    )


def log_subagent_event(
    event: str,
    *,
    status: str,
    elapsed_ms: float | None = None,
    level: int = logging.INFO,
    **_details: Any,
) -> None:
    """Publish a single record, excluding arguments and caller-supplied details."""
    from penguin.multi.executor import current_agent_task

    if event not in {
        "delegate.request",
        "delegate.summary",
        "status.request",
        "status.summary",
        "wait.request",
        "wait.summary",
    }:
        event = "operation"
    if status not in {"started", "completed", "failed", "timeout", "ok"}:
        status = "unknown"
    current = current_agent_task()
    parent, execution = execution_ids()
    logger.log(
        level,
        "subagent.%s status=%s elapsed_ms=%.1f parent_execution_id=%s "
        "child_execution_id=%s provider_execution_id=%s",
        event,
        status,
        elapsed_ms or 0,
        current.ancestors[-1] if current and current.ancestors else parent,
        current.task_id if current else None,
        execution,
    )


@dataclass
class ChildAttempts:
    """Only opaque identifiers and counters survive a provider observation."""

    _attempts: dict[str, tuple[bool, bool]] = field(default_factory=dict, repr=False)
    latest: str | None = None

    def observe(self, lifecycle: Any) -> None:
        """Deduplicate repeated persistence of a single provider invocation."""
        record = lifecycle if isinstance(lifecycle, dict) else None

        def value(name: str) -> Any:
            if record is not None:
                return record.get(name)
            return getattr(lifecycle, name, None)

        request = value("request_id")
        if not isinstance(request, str) or not request:
            return
        # Provider-assigned IDs can contain account or routing details.
        attempt = value("attempt")
        ordinal = attempt if type(attempt) is int else 1
        identifier = f"{request}:{ordinal}".encode(errors="replace")
        self.latest = hashlib.sha256(identifier).hexdigest()[:20]
        status = value("status")
        self._attempts[self.latest] = (
            getattr(status, "value", status) == "disconnected",
            type(attempt) is int and attempt > 1,
        )

    def consume(self) -> tuple[int, int, int]:
        """Release per-request IDs when the child settles."""
        result = (
            len(self._attempts),
            sum(disconnected for disconnected, _ in self._attempts.values()),
            sum(retry for _, retry in self._attempts.values()),
        )
        self._attempts.clear()
        return result


def observe_provider_attempt(lifecycle: Any) -> None:
    """Attribute execution to the current task, including shared-session children."""
    from penguin.multi.executor import current_agent_task

    task = current_agent_task()
    if task is not None and not task.state.terminal:
        try:
            task.attempts.observe(lifecycle)
        except Exception as exc:
            # Provider wrappers can expose lazy or unsupported properties.
            logger.warning("Provider counter unavailable cause=%s", type(exc).__name__)


@dataclass
class ChildMetrics:
    """Lifetime counters per live executor, independent of latest-agent views."""

    settled_tasks: int = 0
    uncertain_tasks: int = 0
    provider_attempts: int = 0
    provider_disconnects: int = 0
    provider_retries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_output_bytes: int = 0
    parents: int = 0
    partial_parents: int = 0

    def parent(self, snapshot: ParentAggregation) -> None:
        """Count a frozen parent exactly once, even when also delivered by event."""
        self.parents += 1
        self.partial_parents += int(
            any(item.partial or item.state != "completed" for item in snapshot.children)
        )

    def settle(self, task: AgentTask, scheduler: dict[str, int]) -> None:
        """Record local settlement once. Provider diagnostics stay at their owner."""
        observed = ChildExecutionOutcome.observe(task)
        self.settled_tasks += 1
        self.uncertain_tasks += int(observed.lifecycle == "outcome_uncertain")
        self.input_tokens += observed.usage.get("input_tokens", 0)
        self.output_tokens += observed.usage.get("output_tokens", 0)
        self.tool_output_bytes += observed.usage.get("tool_output_bytes", 0)
        attempts, disconnects, retries = task.attempts.consume()
        self.provider_attempts += attempts
        self.provider_disconnects += disconnects
        self.provider_retries += retries
        parent, execution = task.execution_ids
        error = observed.error or {}
        logger.info(
            "subagent.settled parent_execution_id=%s child_execution_id=%s "
            "provider_execution_id=%s provider_invocation_ref=%s lifecycle=%s "
            "diagnostic_id=%s retryable=%s queued=%d running=%d waiting=%d "
            "provider_attempts=%d provider_disconnects=%d provider_retries=%d",
            observed.parent_task_id or parent,
            task.task_id,
            execution,
            task.attempts.latest,
            observed.lifecycle,
            error.get("diagnostic_id"),
            error.get("retryable", False),
            scheduler["queued"],
            scheduler["running"],
            scheduler["waiting"],
            attempts,
            disconnects,
            retries,
        )

    def snapshot(self) -> dict[str, int]:
        """Report counters without returning mutable internal state."""
        return asdict(self)
