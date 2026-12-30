"""Account for all child attempts admitted or explicitly observed in one turn."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.multi.outcomes import ChildExecutionOutcome, ParentAggregation
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from penguin.multi.diagnostics import ChildMetrics
    from penguin.multi.executor import AgentExecutor, AgentTask

__all__ = [
    "active_root_turn",
    "aggregate_result",
    "child_turn",
    "forget_child",
    "record_child",
    "record_observations",
]

_CURRENT_TURN: ContextVar[_ParentTurn | None] = ContextVar(
    "penguin_parent_turn", default=None
)


@dataclass
class _ParentTurn:
    """Ownership determines cancellation. Observation alone never owns work."""

    core: Any
    current_task: AgentTask | None
    root: str | None
    turn_id: str = field(default_factory=lambda: uuid4().hex)
    records: dict[str, AgentTask | ChildExecutionOutcome] = field(default_factory=dict)
    owned: dict[str, AgentExecutor] = field(default_factory=dict)
    frozen: ParentAggregation | None = None
    metrics: ChildMetrics | None = None
    closed: bool = False

    def accepts(self, executor: AgentExecutor | None) -> bool:
        from penguin.multi.executor import current_agent_task

        if self.closed or self.frozen or current_agent_task() is not self.current_task:
            return False
        if executor is None:
            return True
        if self.core is not None and executor._core is not self.core:
            return False
        if self.current_task is None and self.root and executor.owner:
            return self.root == executor.owner.root_id
        return True

    def snapshot(self) -> ParentAggregation:
        if self.frozen is None:
            self.frozen = ParentAggregation.collect(
                item
                if isinstance(item, ChildExecutionOutcome)
                else ChildExecutionOutcome.observe(item)
                for item in self.records.values()
            )
            if self.metrics:
                self.metrics.parent(self.frozen)
        return self.frozen


def active_root_turn() -> tuple[Any, str | None, str | None]:
    """Bind parent notices to one live model turn, even in a reused session."""
    turn = _CURRENT_TURN.get()
    if turn is not None and turn.current_task is None and turn.accepts(None):
        return turn.core, turn.root, turn.turn_id
    return None, None, None


@asynccontextmanager
async def child_turn(core: Any = None) -> AsyncIterator[None]:
    """Track this call independently of other turns and nested model calls."""
    from penguin.multi.executor import current_agent_task

    context = get_current_execution_context()
    root = (context.session_id or context.conversation_id) if context else None
    turn = _ParentTurn(core, current_agent_task(), root)
    token = _CURRENT_TURN.set(turn)
    try:
        yield
    except asyncio.CancelledError:
        turn.closed = True
        if turn.owned:
            await asyncio.gather(
                *(
                    executor.cancel_task(task_id)
                    for task_id, executor in turn.owned.items()
                )
            )
        raise
    finally:
        turn.closed = True
        turn.owned.clear()
        turn.records.clear()
        turn.current_task = None
        turn.core = None
        turn.frozen = None
        turn.metrics = None
        _CURRENT_TURN.reset(token)


def record_child(executor: AgentExecutor, task: AgentTask) -> None:
    """Bind cancellation and evidence to a newly admitted immutable task ID."""
    turn = _CURRENT_TURN.get()
    if turn and turn.accepts(executor):
        turn.metrics = executor.metrics
        turn.records[task.task_id] = task
        turn.owned[task.task_id] = executor


def forget_child(task: AgentTask) -> None:
    """Unwind observation of a private task whose admission failed."""
    turn = _CURRENT_TURN.get()
    if turn and turn.records.get(task.task_id) is task:
        turn.records.pop(task.task_id)
        turn.owned.pop(task.task_id, None)


def record_observations(
    executor: AgentExecutor | None, targets: Mapping[str, AgentTask | None]
) -> None:
    """Retain previously admitted and missing targets without owning them."""
    turn = _CURRENT_TURN.get()
    if turn is None or not turn.accepts(executor):
        return
    if executor:
        turn.metrics = executor.metrics
    for key, item in targets.items():
        if item is None:
            turn.records.setdefault(key, ChildExecutionOutcome.missing(key))
        elif item is not turn.current_task:
            if isinstance(turn.records.get(key), ChildExecutionOutcome):
                turn.records.pop(key)
            turn.records[item.task_id] = item


def aggregate_result(result: dict[str, Any]) -> dict[str, Any]:
    """Freeze a public outcome for completion events, callbacks and API replies."""
    turn = _CURRENT_TURN.get()
    if not turn or turn.closed or not turn.records:
        return result
    aggregation = turn.snapshot().to_dict(public=True)
    payload = {**result, "child_aggregation": aggregation}
    if aggregation["complete"]:
        return payload
    # Never hide a provider failure, abort or budget stop behind child status.
    if (
        not result.get("error")
        and not result.get("aborted")
        and not result.get("cancelled")
        and result.get("status")
        in {
            None,
            "completed",
            "ok",
            "done",
            "success",
            "pending_review",
            "implicit_completion",
            "completion_phrase",
        }
        and result.get("finish_status") in {None, "done", "partial"}
    ):
        payload.update(partial=True, finish_status="partial")
        if "status" in result and result["status"] != "pending_review":
            payload["status"] = "partial"
    return payload
