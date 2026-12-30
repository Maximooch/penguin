"""Wall-clock enforcement and evidence for one durable session goal."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.session_goals import GoalConflictError, remaining_goal_seconds

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = [
    "GoalBudgetElapsed",
    "account_progress",
    "budget_result",
    "budget_window",
    "live_budget",
    "remaining_goal_seconds",
]


class GoalBudgetElapsed(TimeoutError):
    """Only the goal-wide deadline expired, independent of provider timeouts."""


@dataclass
class _BudgetWindow:
    claimed: dict[str, Any]
    timer: asyncio.Timeout

    def arm(self, goal: dict[str, Any]) -> None:
        """Apply a user-approved deadline to a live claim without rerunning it."""
        remaining = remaining_goal_seconds(goal)
        if remaining is not None:
            self.timer.reschedule(asyncio.get_running_loop().time() + remaining)
        if self.claimed is not goal:
            self.claimed.update(deepcopy(goal))


def live_budget(
    core: Any, session_id: str, current: dict[str, Any]
) -> _BudgetWindow | None:
    """Only the matching, executing owner can accept a live budget change."""
    if not current.get("active_run_id"):
        return None
    active = getattr(core, "_goal_budget_windows", {}).get(session_id)
    if (
        active is None
        or active.timer.expired()
        or current["status"] != "active"
        or any(
            active.claimed.get(key) != current.get(key)
            for key in ("id", "revision", "active_run_id", "active_run_owner")
        )
    ):
        raise GoalConflictError("The current goal owner cannot accept a budget change")
    return active


@asynccontextmanager
async def budget_window(
    core: Any, session_id: str, claimed: dict[str, Any]
) -> AsyncIterator[None]:
    """Enforce the UTC remainder on a monotonic clock, including later /time edits."""
    windows = getattr(core, "_goal_budget_windows", None)
    if windows is None:
        windows = core._goal_budget_windows = {}
    window = _BudgetWindow(claimed, asyncio.timeout(None))
    windows[session_id] = window
    try:
        async with window.timer:
            window.arm(claimed)
            if remaining_goal_seconds(claimed) == 0:
                raise GoalBudgetElapsed
            yield
        if window.timer.expired():
            # A provider may have swallowed cancellation. Never accept a late done.
            raise GoalBudgetElapsed
    except TimeoutError as exc:
        if window.timer.expired():
            raise GoalBudgetElapsed from exc
        raise
    finally:
        if windows.get(session_id) is window:
            del windows[session_id]


def account_progress(
    goal: dict[str, Any], result: dict[str, Any], *, recorded_actions: int
) -> None:
    """Count only reported iterations and evidenced actions for this allowance."""
    iterations = result.get("iterations")
    if type(iterations) is int and iterations > 0:
        goal["budget_iterations"] += iterations
    actions = result.get("action_results")
    reported = len(actions) if isinstance(actions, list) else 0
    goal["budget_actions"] += max(0, recorded_actions, reported)
    summary = result.get("finish_summary")
    if (
        isinstance(summary, str)
        and summary.strip()
        and result.get("finish_status") == "partial"
    ):
        goal["budget_last_progress"] = summary.strip()[:1_000]


def budget_result(goal: dict[str, Any]) -> dict[str, Any]:
    """Produce an honest, bounded outcome without inferring successful completion."""
    attempts = goal["budget_attempts"]
    actions = goal["budget_actions"]
    iterations = goal["budget_iterations"]
    summary = (
        f"Goal time budget reached after {attempts} attempt(s). "
        f"Recorded {iterations} iteration(s) and {actions} action(s). "
    )
    checkpoint = goal.get("budget_last_progress")
    if isinstance(checkpoint, str) and checkpoint:
        summary += f"Last reported progress: {checkpoint[:1000]} "
    summary += (
        "Acceptance is unconfirmed. Review the saved work and verify the remaining "
        "goal criteria before starting another budget."
    )
    return {
        "status": "time_budget_reached",
        "completion_type": "time_budget_reached",
        "message": summary,
        "evidence": {
            "attempts": attempts,
            "iterations": iterations,
            "actions": actions,
            "goal_tokens_used": goal["tokens_used"],
            "time_budget_seconds": goal["time_budget_seconds"],
            "deadline": goal["time_budget_deadline"],
            "acceptance_confirmed": False,
        },
    }
