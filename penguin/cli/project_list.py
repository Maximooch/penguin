"""Inspect saved projects without starting a provider or an interactive session."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from penguin.project.storage import ProjectStorage

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main", "project_list"]


def project_list(
    workspace: Annotated[
        Path | None, typer.Option("--workspace", help="Penguin data workspace")
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit project summaries as JSON")
    ] = False,
) -> None:
    """List projects with full IDs and task counts. No provider is required."""
    if workspace is None:
        if configured := os.environ.get("PENGUIN_WORKSPACE"):
            workspace = Path(configured)
        else:
            from penguin.config import get_workspace_root

            workspace = get_workspace_root()
    try:
        rows = ProjectStorage.projects_with_counts(
            workspace.expanduser() / "projects.db"
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        typer.echo("Could not read the projects database.", err=True)
        raise typer.Exit(1) from exc
    if json_output:
        typer.echo(json.dumps(rows))
        return
    if not rows:
        typer.echo(
            "No projects found. Create one with 'penguin project create <name>'."
        )
        return
    table = Table(title="Projects")
    table.add_column("ID", no_wrap=True, min_width=16)
    for name in ("Name", "Status", "Tasks", "Created"):
        table.add_column(name)
    for row in rows:
        table.add_row(
            Text(row["id"]),
            Text(row["name"]),
            Text(row["status"]),
            str(row["task_count"]),
            Text(row["created_at"][:16]),
        )
    Console().print(table)


def main(argv: Sequence[str]) -> int:
    """Dispatch before importing the interactive CLI or its setup wizard."""
    app = typer.Typer()
    app.command()(project_list)
    try:
        app(args=list(argv), prog_name="penguin project list")
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0
