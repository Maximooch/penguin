"""Lightweight daemon, channel and scheduler commands. No local model required."""

from __future__ import annotations

import asyncio
import json
import sys
import webbrowser
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import typer

from penguin.constants import DEFAULT_WEB_PORT
from penguin.daemon import control
from penguin.daemon.client import connect_info, deliveries, rpc
from penguin.daemon.units import render_unit

__all__ = ["daemon_app", "prompt", "schedule_app"]

daemon_app = typer.Typer(
    help="Manage the loopback gateway and its clients.", no_args_is_help=True
)
schedule_app = typer.Typer(
    help="Manage UTC cron jobs and interval heartbeats.", no_args_is_help=True
)


def _fail(error: Exception) -> None:
    """Report a CLI failure without a traceback or any transport credentials."""
    typer.echo(str(error), err=True)
    raise typer.Exit(1)


def _call(method: str, params: dict[str, Any] | None = None) -> Any:
    """Run one RPC on this synchronous command's event loop."""
    try:
        return asyncio.run(rpc(method, params))
    except control.DaemonError as exc:
        _fail(exc)


@daemon_app.command("start")
def start(port: int = typer.Option(DEFAULT_WEB_PORT, min=1, max=65535)) -> None:
    """Start the daemon in the current project and wait for readiness."""
    try:
        info = control.start(port)
    except (control.DaemonError, OSError) as exc:
        _fail(exc)
    typer.echo(f"Penguin is running at {info.url} (PID {info.pid})")
    typer.echo("Open the control UI with 'penguin daemon dashboard'.")


@daemon_app.command("stop")
def stop() -> None:
    """Gracefully stop the active local daemon."""
    try:
        stopped = control.stop()
    except (control.DaemonError, OSError) as exc:
        _fail(exc)
    typer.echo("Penguin stopped." if stopped else "Penguin is already stopped.")


@daemon_app.command("status")
def status(as_json: bool = typer.Option(False, "--json")) -> None:
    """Show process, project, endpoint and worker generation."""
    info = control.current()
    if as_json:
        typer.echo(info.model_dump_json() if info else '{"state":"stopped"}')
    elif info:
        typer.echo(f"{info.state}  PID {info.pid}  {info.url}  {info.project}")
    else:
        typer.echo("Penguin is stopped.")


@daemon_app.command("logs")
def logs(
    follow: bool = typer.Option(False, "--follow", "-f"),
    lines: int = typer.Option(100, "--lines", "-n", min=0),
) -> None:
    """Tail supervisor and web worker output."""
    for line in control.logs(lines, follow=follow):
        typer.echo(line, nl=False)


@daemon_app.command("unit")
def unit(
    kind: Literal["systemd", "launchd"],
    port: int = typer.Option(DEFAULT_WEB_PORT, min=1, max=65535),
) -> None:
    """Print a user service definition for the current project."""
    typer.echo(render_unit(kind, port, Path.cwd()), nl=False)


@daemon_app.command("dashboard")
def dashboard() -> None:
    """Authorize this browser using the local token without printing the token."""
    try:
        info, token = connect_info()
    except control.DaemonError as exc:
        _fail(exc)
    if not webbrowser.open(f"{info.url}/dashboard#local_token={quote(token, safe='')}"):
        _fail(control.DaemonError(f"Open {info.url}/dashboard in a browser."))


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


@daemon_app.command("chat")
def chat(
    message: str | None = typer.Argument(None),
    agent: str = "default",
    resume: str | None = None,
    as_json: bool = typer.Option(False, "--json"),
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


@daemon_app.command("listen")
def listen(as_json: bool = typer.Option(False, "--json")) -> None:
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
    except control.DaemonError as exc:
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
    """Show the last 100 run outcomes, most recent first."""
    typer.echo(json.dumps(_call("jobs.runs", {"id": name}), indent=2))


@schedule_app.command("remove")
def remove_job(name: str) -> None:
    """Unschedule future runs."""
    _call("jobs.remove", {"id": name})
    typer.echo(f"Removed {name}")
