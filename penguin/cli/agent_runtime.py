"""Inspect and control persisted child agents without initializing a provider."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from penguin.multi.administration import AgentAdministration

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

__all__ = ["AGENT_RUNTIME_COMMANDS", "main", "register_runtime_commands"]

Workspace = Annotated[
    Path | None, typer.Option("--workspace", help="Penguin workspace")
]
Root = Annotated[
    str | None, typer.Option("--root-session", help="Select one root session")
]
Json = Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON")]
Watch = Annotated[bool, typer.Option("--watch", "-w", help="Refresh every two seconds")]


@contextmanager
def _admin(workspace: Path | None, root: str | None) -> Iterator[AgentAdministration]:
    try:
        if workspace is None:
            configured = os.environ.get("PENGUIN_WORKSPACE")
            if configured:
                workspace = Path(configured)
            else:
                from penguin.config import get_workspace_root

                workspace = get_workspace_root()
        yield AgentAdministration(workspace.expanduser().resolve(), root)
    except (ValueError, OSError, sqlite3.Error) as error:
        typer.echo(f"Agent command failed: {error}", err=True)
        raise typer.Exit(code=1) from error


def _emit(data: Any) -> None:
    # Rich wraps long JSON at the console width, invalidating string tokens.
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _agent_table(rows: list[dict[str, Any]]) -> Table:
    table = Table("Root session", "Agent", "Parent", "Model", "State", "Paused")
    for row in rows:
        table.add_row(
            Text(row["root_session_id"]),
            Text(row["id"]),
            Text(row["parent"] or "—"),
            Text(row.get("model", {}).get("model") or "—"),
            Text(row.get("state", "parent")),
            "yes" if row.get("paused") else "",
        )
    return table


def _task_table(view: dict[str, Any]) -> Table:
    table = Table("Root session", "Agent", "Task ID", "State", "Outcome")
    for task in view["tasks"]:
        table.add_row(
            Text(task["root_session_id"]),
            Text(task["agent_id"]),
            Text(task["task_id"]),
            Text(task["state"]),
            Text(task["outcome"]["lifecycle"]),
        )
    return table


def _list(
    workspace: Workspace = None, root: Root = None, json_output: Json = False
) -> None:
    """List persisted children and their recorded parents."""
    with _admin(workspace, root) as admin:
        rows = admin.roster()
        if json_output:
            _emit(rows)
        else:
            Console().print(_agent_table(rows))


def _tree(
    workspace: Workspace = None, root: Root = None, json_output: Json = False
) -> None:
    """Show parent relationships and shared sessions or context windows."""
    with _admin(workspace, root) as admin:
        if json_output:
            _emit(admin.tree())
            return
        tree = Tree("Agent sessions")
        roots = {}
        nodes = {}
        for row in admin.roster():
            session = row["root_session_id"]
            if session not in roots:
                roots[session] = tree.add(Text(session))
            parent = nodes.get((session, row["parent"]), roots[session])
            labels = [row["id"]]
            if row.get("paused"):
                labels.append("paused")
            if row.get("share_session"):
                labels.append("shared session")
            elif row.get("share_context_window"):
                labels.append("shared context")
            nodes[session, row["id"]] = parent.add(Text(" · ".join(labels)))
        Console().print(tree)


def _status(
    agent_id: Annotated[str | None, typer.Argument(help="Child ID, omit for all")] = None,
    workspace: Workspace = None,
    root: Root = None,
    json_output: Json = False,
    watch: Watch = False,
) -> None:
    """Show the current or most recent state for each selected agent."""
    with _admin(workspace, root) as admin:

        def rows() -> list[dict[str, Any]]:
            return [
                row for row in admin.roster() if not agent_id or row["id"] == agent_id
            ]

        if json_output:
            _emit(rows())
        elif watch:
            with Live(_agent_table(rows()), refresh_per_second=1) as live:
                while True:
                    time.sleep(2)
                    live.update(_agent_table(rows()))
        else:
            Console().print(_agent_table(rows()))


def _tasks(
    workspace: Workspace = None,
    root: Root = None,
    json_output: Json = False,
    watch: Watch = False,
    agent_id: Annotated[str | None, typer.Option("--agent")] = None,
) -> None:
    """List attempt history with immutable task IDs, including retired agents."""
    with _admin(workspace, root) as admin:
        if json_output:
            _emit(admin.tasks(agent_id))
        elif watch:
            with Live(_task_table(admin.tasks(agent_id)), refresh_per_second=1) as live:
                while True:
                    time.sleep(2)
                    live.update(_task_table(admin.tasks(agent_id)))
        else:
            Console().print(_task_table(admin.tasks(agent_id)))


def _action(
    context: typer.Context,
    identifier: Annotated[
        str, typer.Argument(help="Task ID for cancel, child ID otherwise")
    ],
    workspace: Workspace = None,
    root: Root = None,
    json_output: Json = False,
) -> None:
    with _admin(workspace, root) as admin:
        result = admin.update(context.info_name or "", identifier)
        if json_output:
            _emit(result)
        else:
            typer.echo(f"{identifier} {result['status']}")


_ACTIONS = {
    "pause": "Block future assignments without interrupting current work.",
    "resume": "Allow new assignments without replaying earlier tasks.",
    "cancel": "Request cancellation of one task by its immutable task ID.",
    "delete": "Retire an idle leaf child and preserve its conversation and history.",
}
_VIEWS = {"list": _list, "tree": _tree, "status": _status, "tasks": _tasks}
AGENT_RUNTIME_COMMANDS = frozenset({*_ACTIONS, *_VIEWS})


def register_runtime_commands(app: typer.Typer) -> None:
    """Install the same commands on standalone and full CLI dispatchers."""
    for name, view in _VIEWS.items():
        app.command(name)(view)
    for name, help_text in _ACTIONS.items():
        app.command(name, help=help_text)(_action)


def main(argv: Sequence[str]) -> int:
    """Run administrative commands before importing the interactive CLI."""
    app = typer.Typer()
    register_runtime_commands(app)
    try:
        app(args=list(argv), prog_name="penguin agent")
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0
