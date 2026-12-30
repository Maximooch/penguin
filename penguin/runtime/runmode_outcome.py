"""Bounded terminal outcomes for continuous and single-selection project execution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["RunModeOutcome"]

_ENDINGS = {
    "no_project_tasks_available": (
        "idle",
        "idle_no_ready_tasks",
        "No ready tasks remain.",
    ),
    "project_tasks_blocked": (
        "idle",
        "idle_no_ready_tasks",
        "The remaining tasks are blocked by dependencies.",
    ),
    "time_limit_reached": (
        "stopped",
        "time_limit_reached",
        "The explicit run time limit was reached.",
    ),
    "project_budget_reached": (
        "stopped",
        "time_limit_reached",
        "The project time budget was reached.",
    ),
    "timed_out": (
        "timed_out",
        "time_limit_reached",
        "The task execution budget was reached.",
    ),
    "waiting_input": (
        "waiting_input",
        "clarification_needed",
        "Waiting for an answer.",
    ),
    "pending_review": (
        "pending_review",
        "pending_review",
        "The selected task is ready for review.",
    ),
    "user_specified": ("completed", "user_specified", "The requested task finished."),
    "shutdown": ("stopped", "shutdown", "RunMode stopped."),
    "interrupted": ("interrupted", "interrupted", "RunMode was interrupted."),
    "emergency_stop": ("stopped", "emergency_stop", "An emergency stop was requested."),
    "unfinished_execution": (
        "incomplete",
        "unfinished_execution",
        "The selected task did not finish.",
    ),
    "task_unavailable": (
        "blocked",
        "task_unavailable",
        "The selected task changed or is no longer available.",
    ),
    "review_rejected": (
        "blocked",
        "review_rejected",
        "Review requires additional execution evidence.",
    ),
}


@dataclass
class RunModeOutcome:
    """Represent the exit reason without copying task metadata or model/tool output."""

    project_id: str | None
    reason: str = "shutdown"
    task_id: str | None = None
    submitted: int = 0
    question: str = ""

    def view(self) -> dict[str, Any]:
        """Only a waiting run can display its question in the terminal summary."""
        status, completion, message = _ENDINGS.get(
            self.reason, (self.reason, self.reason, "Task execution stopped.")
        )
        if status == "waiting_input" and self.question:
            message = self.question[:4096]
        return {
            "status": status,
            "completion_type": completion,
            "reason": self.reason,
            "message": message,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "submitted_for_review": self.submitted,
        }
