"""Lightweight entry point shared by Penguin, service managers and child processes."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.daemon.state import (
    DEFAULT_PORT,
    Layout,
    normalize_host,
    resolve_workspace,
    validate_port,
    workspace_environment,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="penguin")
    groups = parser.add_subparsers(dest="group", required=True)
    for group, commands in (
        (
            "daemon",
            (
                "run",
                "start",
                "status",
                "stop",
                "logs",
                "unit",
                "chat",
                "listen",
                "dashboard",
            ),
        ),
        ("maintenance", ("run",)),
        ("service", ("install", "uninstall")),
    ):
        actions = groups.add_parser(group).add_subparsers(dest="action", required=True)
        for command in commands:
            sub = actions.add_parser(command)
            sub.add_argument("--workspace", help="Penguin workspace directory")
            if (
                group == "daemon" and command in {"run", "start", "unit"}
            ) or command == "install":
                sub.add_argument(
                    "--project", help="Project directory for tools and configuration"
                )
                sub.add_argument("--host", default="127.0.0.1", help="Loopback address")
                sub.add_argument(
                    "--port",
                    type=int,
                    default=os.getenv("PENGUIN_DAEMON_PORT", str(DEFAULT_PORT)),
                )
            if command in {"start", "stop"}:
                sub.add_argument(
                    "--timeout", type=float, default=45.0, help="Wait in seconds"
                )
            if (
                command in {"status", "start", "chat", "listen"}
                or group == "maintenance"
            ):
                sub.add_argument("--json", action="store_true")
            if command == "unit":
                sub.add_argument("kind", choices=("systemd", "launchd"))
            if command == "chat":
                sub.add_argument("message", nargs="?")
                sub.add_argument("--agent", default="default")
                sub.add_argument("--resume")
            if command == "logs":
                sub.add_argument("-f", "--follow", action="store_true")
                sub.add_argument("-n", "--lines", type=int, default=100)
            if group in {"maintenance", "service"}:
                sub.add_argument("--dry-run", action="store_true")
            if group == "service":
                sub.add_argument(
                    "--platform", choices=("darwin", "linux"), help="Preview only"
                )
                if command == "install":
                    sub.add_argument(
                        "--maintenance",
                        action="store_true",
                        help="Run maintenance nightly",
                    )
    return parser


def _print_summary(result: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, sort_keys=True))
    else:
        for key, value in result.items():
            print(f"{key} = {value}")


def _dispatch(args: argparse.Namespace, layout: Layout) -> int:
    if hasattr(args, "port"):
        args.host, args.port = normalize_host(args.host), validate_port(args.port)
    if hasattr(args, "timeout") and (
        not math.isfinite(args.timeout) or args.timeout <= 0
    ):
        raise ValueError("--timeout must be a positive finite number")
    if args.group == "service":
        from penguin.daemon.services import manage

        if args.platform and not args.dry_run:
            raise ValueError("--platform is available only with --dry-run")
        print(
            manage(
                layout,
                install=args.action == "install",
                dry_run=args.dry_run,
                platform=args.platform or sys.platform,
                host=getattr(args, "host", "127.0.0.1"),
                port=getattr(args, "port", DEFAULT_PORT),
                maintenance=getattr(args, "maintenance", False),
            )
        )
    elif args.group == "maintenance":
        from penguin.daemon.maintenance import maintain

        _print_summary(maintain(layout, dry_run=args.dry_run), as_json=args.json)
    elif args.action == "run":
        from penguin.daemon.gateway import run

        return run(layout, args.host, args.port)
    elif args.action == "unit":
        from penguin.daemon.services import render_units

        platform = "linux" if args.kind == "systemd" else "darwin"
        unit = render_units(layout, platform=platform, host=args.host, port=args.port)[
            0
        ]
        print(unit.data.decode(), end="")
    elif args.action in {"chat", "listen", "dashboard"}:
        from penguin.cli.daemon import run_client

        return run_client(args)
    else:
        from penguin.daemon import control

        if args.action in {"status", "start"}:
            result = (
                control.start(layout, args.host, args.port, timeout=args.timeout)
                if args.action == "start"
                else control.status(layout)
            )
            _print_summary(result, as_json=args.json)
            return int(not result["ready"])
        if args.action == "stop":
            changed = control.stop(layout, timeout=args.timeout)
            print("Daemon stopped" if changed else "Daemon already stopped")
        elif args.action == "logs":
            if not 0 <= args.lines <= 100_000:
                raise ValueError("--lines must be between 0 and 100000")
            for line in control.log_lines(layout, count=args.lines, follow=args.follow):
                print(line, end="", flush=True)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run a daemon command without importing the web stack for status or logs."""
    try:
        args = _parser().parse_args(argv)
        project = getattr(args, "project", None)
        if hasattr(args, "project") and not project and not args.workspace:
            project = (
                os.environ.get("PENGUIN_PROJECT_ROOT")
                or os.environ.get("PENGUIN_CWD")
                or os.getcwd()
            )
        layout = Layout.for_workspace(
            resolve_workspace(args.workspace),
            project=Path(project).expanduser() if project else None,
        )
        with workspace_environment(layout):
            return _dispatch(args, layout)
    except KeyboardInterrupt:
        return 130
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        print(f"Penguin command failed. {exc}", file=sys.stderr)
        return 1
