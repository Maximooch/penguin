"""CLI display and exit behavior for the shared project launcher."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import typer
from rich.text import Text

from penguin.project.commands import ProjectCommand
from penguin.project.exceptions import ProjectError, ValidationError
from penguin.utils.errors import RunModeBusyError

if TYPE_CHECKING:
    from pathlib import Path

    from rich.console import Console

__all__ = ["display_run_outcome", "execute_project"]


def _text(value: str) -> Text:
    """Keep provider questions and task names literal in the terminal."""
    return Text(
        "".join(char if char.isprintable() or char == "\n" else " " for char in value)
    )


async def execute_project(
    *,
    core: Any,
    console: Console,
    continuous: bool,
    time_limit: int | None,
    project_identifier: str | None = None,
    spec_file: Path | None = None,
) -> None:
    """Render the same outcome as HTTP, including blocked and waiting states."""
    if not getattr(core, "project_manager", None):
        console.print("Project manager not available.")
        raise typer.Exit(1)
    command = ProjectCommand(core, continuous=continuous, time_limit=time_limit)
    try:
        if spec_file is not None:
            imported = await command.run(
                spec_path=str(spec_file), markdown_content=None
            )
            summary = imported["execution"]
            count = imported["parse"]["creation_result"]["tasks_created"]
            console.print(_text(f"Imported {count} tasks."))
        else:
            summary = await command.start(project_identifier or "")
    except (ProjectError, ValidationError, FileNotFoundError, RunModeBusyError) as exc:
        console.print(_text(str(exc)), style="red")
        raise typer.Exit(1) from exc

    project = summary["project"]
    execution = summary["execution"]
    result = execution["result"] or {}
    console.print(_text(f"Project {project['name']} ({project['id']})"))
    console.print(
        _text(f"Mode: {execution['mode']}. Ready at start: {execution['ready_tasks']}.")
    )
    display_run_outcome(console, result)


def display_run_outcome(console: Console, result: dict[str, Any]) -> None:
    """Report RunMode's returned status without replaying raw model output."""
    status = result.get("status") or "unknown"
    reason = result.get("reason") or result.get("completion_type")
    console.print(
        _text(
            f"Status: {status}"
            + (f" ({reason})" if reason and reason != status else "")
        )
    )
    if result.get("message") and (
        "submitted_for_review" in result or status in {"waiting_input", "timed_out"}
    ):
        console.print(_text(str(result["message"])))
    if task_id := result.get("task_id"):
        console.print(_text(f"Task: {task_id}"))
        if status == "waiting_input":
            console.print(
                _text(f"To answer, use penguin project task answer {task_id}.")
            )
    if status not in {
        "pending_review",
        "waiting_input",
        "idle",
        "completed",
        "succeeded",
        "success",
    }:
        raise typer.Exit(1)
