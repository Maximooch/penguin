"""Deliver each completed prerequisite before running its dependent child."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from penguin.tools.runtime import ToolResult, execute_tool_calls_ordered

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.tools.runtime import ToolCall, ToolExecutionPolicy, ToolExecutor

__all__ = ["deliver_ordered_children"]

logger = logging.getLogger(__name__)


async def deliver_ordered_children(
    calls: list[ToolCall],
    execute: ToolExecutor,
    *,
    policy: ToolExecutionPolicy,
    started: Callable[[ToolCall], Awaitable[None]],
    persist: Callable[[ToolCall, ToolResult], None] | None,
    publish: Callable[[ToolCall, ToolResult], Awaitable[None]],
) -> list[ToolResult]:
    """Settle children in order and retain partial progress on interruption.

    An active call can have external side effects even if its awaiter was
    cancelled. Only work that never started is known to have been cancelled.
    """
    outcomes: list[ToolResult] = []
    active = False
    stopped = False
    one = replace(policy, max_calls=1)
    try:
        for call in calls:
            if policy.max_calls is not None and len(outcomes) >= policy.max_calls:
                break
            await started(call)
            active = True
            (result,) = await execute_tool_calls_ordered([call], execute, policy=one)
            if result.call_id != call.id:
                raise ValueError("Child result does not match the admitted call")
            active = False
            outcomes.append(result)
            if persist is not None:
                persist(call, result)
            await publish(call, result)
            if policy.stop_on_error and result.status != "completed":
                break
        stopped = True
        return outcomes
    finally:
        remaining = calls[len(outcomes) :]
        pending: list[tuple[ToolCall, ToolResult]] = []
        for index, call in enumerate(remaining):
            unknown = index == 0 and active
            result = ToolResult(
                call_id=call.id,
                name=call.name,
                status="unknown" if unknown else "cancelled",
                output=(
                    "Interrupted during execution. Inspect the outcome before retrying."
                    if unknown
                    else "Cancelled before execution."
                ),
            )
            pending.append((call, result))
            if persist is not None:
                try:
                    persist(call, result)
                except Exception:
                    if stopped:
                        raise
                    logger.exception("Failed to record interrupted child state")
        # Persist the entire suffix before an observer can fail or disconnect.
        for call, result in pending:
            try:
                await publish(call, result)
            except asyncio.CancelledError:
                raise
            except Exception:
                if stopped:
                    raise
                logger.exception("Failed to publish interrupted child state")
