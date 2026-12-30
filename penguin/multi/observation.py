"""Read immutable task observations and expose bounded, structured results."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

from penguin.multi.aggregation import record_observations
from penguin.multi.outcomes import ChildExecutionOutcome, ParentAggregation

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penguin.multi.executor import AgentExecutor, AgentTask

__all__ = ["agent_status", "wait_for_agents"]


def _status(
    executor: AgentExecutor, task: AgentTask, *, include_result: bool
) -> dict[str, Any]:
    # A new turn may start on this agent while a caller waits on the previous one.
    if executor.latest(task.agent_id) is task:
        status = executor.get_status(task.agent_id)
    else:
        status = executor.status_for(task)
    if status is None:
        raise ValueError("Unknown agent task")
    outcome = ChildExecutionOutcome.observe(task)
    allowed = {
        "runtime_id",
        "session_id",
        "parent",
        "share_session",
        "share_context_window",
    }
    result = {
        **status,
        "error": outcome.error,
        "metadata": {k: v for k, v in status["metadata"].items() if k in allowed},
        "outcome": outcome.to_dict(public=not include_result),
    }
    owner = executor.owner
    spec = owner.runtimes.get(task.agent_id) if owner else None
    if spec and spec.environment_id and task.runtime_id == spec.runtime_id:
        from penguin.multi.environments import environment_view

        result["environment_id"] = spec.environment_id
        result["environment"] = environment_view(owner.core, spec)
    if include_result:
        result["result"] = outcome.summary or None
    else:
        result.pop("result", None)
    return result


def _idle(executor: AgentExecutor, agent_id: str) -> dict[str, Any] | None:
    """An admitted child may have accepted mail before its first task."""
    owner = executor.owner
    spec = owner.runtimes.get(agent_id) if owner else None
    if not spec:
        return None
    return {
        "agent_id": agent_id,
        "runtime_id": spec.runtime_id,
        "state": "idle",
        "paused": executor.is_paused(agent_id),
        "messaging": executor.messaging_status(agent_id, spec.runtime_id),
    }


def agent_status(
    executor: AgentExecutor | None, request: Mapping[str, Any]
) -> dict[str, Any]:
    """Read a specific attempt or the latest attempt of each selected child."""
    agent_id = request.get("id")
    task_id = request.get("task_id")
    if agent_id and task_id:
        raise ValueError("Choose an agent ID or a task ID")
    include = request.get("include_result") is True
    offset = request.get("result_offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("result_offset must be a non-negative integer")
    if "result_offset" in request and (not include or not (agent_id or task_id)):
        raise ValueError("Select an agent or task and set include_result to true")
    if agent_id or task_id:
        identifier = task_id or agent_id
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("Agent or task ID must be a non-empty string")
        task = None
        if executor is not None:
            task = (
                executor.task_by_id(task_id) if task_id else executor.latest(agent_id)
            )
        if task is None or executor is None:
            if executor and agent_id and (idle := _idle(executor, agent_id)):
                return {"status": "ok", "agent": idle}
            return {"error": "agent_task_not_found", "id": identifier}
        record_observations(executor, {identifier: task})
        status = _status(executor, task, include_result=include)
        if include and task.state.terminal:
            result = task.raw_result
            owner = executor.owner
            if task.stored_outcome and owner and owner.store:
                result = owner.store.evidence(owner.root_id, task.task_id)
            if isinstance(result, dict):
                result = result.get("assistant_response") or result.get(
                    "finish_summary"
                )
            if isinstance(result, str):
                end = offset + 4000
                status["result"] = result[offset:end]
                status["next_offset"] = end if end < len(result) else None
        return {"status": "ok", "agent": status}
    if executor is None:
        return {"status": "ok", "agents": {}}
    agents = {
        agent: _status(executor, record, include_result=include)
        for agent in executor.observable_agents()
        if (record := executor.latest(agent)) is not None
    }
    if executor.owner:
        for agent in executor.owner.runtimes:
            if executor.latest(agent) is None and (idle := _idle(executor, agent)):
                agents[agent] = idle
    return {"status": "ok", "agents": agents, "stats": executor.get_stats()}


def _targets(
    executor: AgentExecutor | None,
    request: Mapping[str, Any],
) -> dict[str, AgentTask | None]:
    ids, task_ids = request.get("ids"), request.get("task_ids")
    if ids is not None and task_ids is not None:
        raise ValueError("Choose ids or task_ids")
    requested = ids if task_ids is None else task_ids
    if requested is None:
        requested = executor.observable_agents() if executor else []
    if not isinstance(requested, list) or not all(
        isinstance(key, str) and key.strip() for key in requested
    ):
        raise ValueError("Expected a list of non-empty IDs")
    if executor is None:
        return {key: None for key in requested}
    lookup = executor.latest if task_ids is None else executor.task_by_id
    return {key: lookup(key) for key in requested}


async def wait_for_agents(
    executor: AgentExecutor | None,
    request: Mapping[str, Any],
) -> dict[str, Any]:
    """Observe the task IDs bound at entry. A deadline does not cancel a turn."""
    timeout = request.get("timeout")
    if timeout is not None and (
        type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0
    ):
        raise ValueError("timeout must be a finite, non-negative number")
    targets = _targets(executor, request)
    record_observations(executor, targets)
    started = time.monotonic()
    scans = 0
    while True:
        scans += 1
        statuses = {}
        outcomes = []
        pending = []
        for key, record in targets.items():
            if record is None or executor is None:
                outcome = ChildExecutionOutcome.missing(key)
                status = {
                    "agent_id": key,
                    "state": "not_found",
                    "result": None,
                    "error": outcome.error,
                    "outcome": outcome.to_dict(),
                }
            else:
                status = _status(executor, record, include_result=True)
                outcome = ChildExecutionOutcome.observe(record)
                if not record.state.terminal:
                    pending.append(record)
            statuses[key] = status
            outcomes.append(outcome)
        elapsed = time.monotonic() - started
        timed_out = bool(pending and timeout is not None and elapsed >= timeout)
        if not pending or timed_out or executor is None:
            break
        await executor.wait_for_records(
            pending, timeout=max(0, timeout - elapsed) if timeout is not None else None
        )

    aggregation = ParentAggregation.collect(outcomes).to_dict()
    return {
        "status": "timeout" if timed_out else "ok",
        "wait_timed_out": timed_out,
        "results": {
            key: (
                {"state": item["state"], "result": item["result"]}
                if timed_out
                else item["result"]
            )
            for key, item in statuses.items()
        },
        "completed": len(aggregation["successful"]),
        "elapsed_seconds": round(elapsed, 3),
        "poll_count": scans,
        "waited_agent_ids": [item.agent_id for item in outcomes],
        "waited_task_ids": [item.task_id for item in outcomes if item.task_id],
        "agent_status": statuses,
        "aggregation": aggregation,
    }
