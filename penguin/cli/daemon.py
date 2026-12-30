"""Lightweight daemon, channel and scheduler commands. No local model required."""

from __future__ import annotations

import asyncio
import json
import sys
import webbrowser
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import typer

from penguin.daemon.client import DaemonError, connect_info, deliveries, rpc
from penguin.daemon.state import Layout, resolve_workspace, workspace_environment

if TYPE_CHECKING:
    import argparse

__all__ = ["prompt", "register_daemon_command", "run_client", "schedule_app"]

schedule_app = typer.Typer(
    help="Manage UTC cron jobs and interval heartbeats.", no_args_is_help=True
)


def register_daemon_command(root: typer.Typer) -> None:
    """Forward the full CLI to the lightweight parser used by user services."""

    @root.command(
        "daemon",
        add_help_option=False,
        context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    )
    def daemon(ctx: typer.Context) -> None:
        """Manage the workspace daemon and its local clients."""
        from penguin.daemon.cli import main

        raise typer.Exit(main(["daemon", *ctx.args]))


@schedule_app.callback()
def schedule(ctx: typer.Context, workspace: str | None = None) -> None:
    """Select the same workspace used by the daemon and its other clients."""
    if workspace:
        layout = Layout.for_workspace(resolve_workspace(workspace))
        ctx.with_resource(workspace_environment(layout))


def run_client(args: argparse.Namespace) -> int:
    """Run a client operation after the daemon CLI selects the workspace."""
    try:
        if args.action == "dashboard":
            dashboard()
        elif args.action == "chat":
            chat(args.message, args.agent, args.resume, args.json)
        else:
            listen(args.json)
    except typer.Exit as exc:
        return exc.exit_code
    return 0


def _fail(error: Exception) -> None:
    """Report a CLI failure without a traceback or any transport credentials."""
    typer.echo(str(error), err=True)
    raise typer.Exit(1)


def _call(method: str, params: dict[str, Any] | None = None) -> Any:
    """Run one RPC on this synchronous command's event loop."""
    try:
        return asyncio.run(rpc(method, params))
    except DaemonError as exc:
        _fail(exc)


def dashboard() -> None:
    """Authorize this browser using the local token without printing the token."""
    try:
        info, token = connect_info()
    except DaemonError as exc:
        _fail(exc)
    if not webbrowser.open(f"{info.url}/dashboard#local_token={quote(token, safe='')}"):
        _fail(DaemonError(f"Open {info.url}/dashboard in a browser."))


def prompt(text: str, agent: str, session: str | None, output_format: str) -> str:
    """Send a headless CLI turn to the gateway and return its reusable session."""
    if output_format not in {"json", "text"}:
        raise typer.BadParameter("Daemon output must be text or json")
    result = _call(
        "chat",
        {
            "text": sys.stdin.read() if text == "-" else text,
            "agent_id": agent,
            "session_id": session,
        },
    )
    typer.echo(json.dumps(result) if output_format == "json" else result["text"])
    return result["session_id"]


def chat(
    message: str | None = None,
    agent: str = "default",
    resume: str | None = None,
    as_json: bool = False,
) -> None:
    """Send one prompt or keep a conversation open. Use /exit to leave."""
    output = "json" if as_json else "text"
    if message is not None:
        prompt(message, agent, resume, output)
        return
    while True:
        try:
            line = input("You > ")
        except EOFError:
            break
        if line.strip() == "/exit":
            break
        if line.strip():
            resume = prompt(line, agent, resume, output)
    if resume:
        typer.echo(f"Resume with penguin daemon chat --resume {resume}", err=True)


def listen(as_json: bool = False) -> None:
    """Receive live results from jobs scheduled with --channel cli."""

    async def follow() -> None:
        async for item in deliveries():
            if as_json:
                typer.echo(json.dumps(item))
            else:
                typer.echo(f"[{item.get('job_id')}] {item['text']}")

    try:
        asyncio.run(follow())
    except KeyboardInterrupt:
        return
    except DaemonError as exc:
        _fail(exc)


@schedule_app.command("add")
def add_job(
    name: str,
    prompt: str,
    cron: str | None = None,
    every: int | None = None,
    agent: str = "default",
    timeout: int = 600,
    offset: int = 0,
    webhook: str | None = None,
    session: str | None = None,
    channel: str | None = None,
) -> None:
    """Schedule PROMPT with --cron '0 9 * * 1-5' (UTC) or --every SECONDS."""
    destinations = {"webhook": webhook, "session": session, "channel": channel}
    selected = [(k, v) for k, v in destinations.items() if v is not None]
    if len(selected) > 1:
        raise typer.BadParameter("Choose one delivery destination")
    destination, target = selected[0] if selected else ("human", None)
    result = _call(
        "jobs.add",
        {
            "id": name,
            "prompt": prompt,
            "cron_expression": cron,
            "interval_seconds": every,
            "agent_id": agent,
            "timeout_seconds": timeout,
            "offset_seconds": offset,
            "delivery": {"channel": destination, "target": target},
        },
    )
    typer.echo(f"Scheduled {result['id']}")


@schedule_app.command("list")
def list_jobs() -> None:
    """Show this project's schedules and next due times (Unix seconds)."""
    typer.echo(json.dumps(_call("jobs.list"), indent=2))


@schedule_app.command("runs")
def runs(name: str) -> None:
    """Show execution and delivery separately for up to 100 recent Runs."""
    typer.echo(json.dumps(_call("jobs.runs", {"id": name}), indent=2))


@schedule_app.command("cancel")
def cancel_run(run_id: str) -> None:
    """Request a stop for one Run ID. Leave future ticks scheduled."""
    typer.echo(json.dumps(_call("jobs.cancel", {"run_id": run_id}), indent=2))


@schedule_app.command("remove")
def remove_job(name: str) -> None:
    """Unschedule future runs."""
    _call("jobs.remove", {"id": name})
    typer.echo(f"Removed {name}")
