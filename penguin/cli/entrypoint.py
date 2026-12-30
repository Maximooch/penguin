"""Command dispatcher for Penguin CLI and TUI entrypoints.

This module provides a single front door (`penguin`) that defaults to the
Penguin TUI while preserving explicit routes for headless CLI workflows.
"""

from __future__ import annotations

import sys
from contextlib import redirect_stdout
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

_FORCE_TUI_ALIASES = {"tui", "ptui"}
_FORCE_CLI_ALIASES = {"cli", "headless"}
_DAEMON_COMMANDS = {"daemon", "maintenance", "schedule", "service"}

_CLI_COMMANDS = {
    *_DAEMON_COMMANDS,
    "agent",
    "archive",
    "memory",
    "chat",
    "config",
    "coord",
    "environment",
    "help",
    "mcp",
    "msg",
    "permissions",
    "perf-test",
    "perf_test",
    "profile",
    "project",
    "prompt",
    "skill",
}

_CLI_FLAGS = {
    "-c",
    "-h",
    "-p",
    "-v",
    "--247",
    "--continuous",
    "--continue",
    "--description",
    "--fast-startup",
    "--help",
    "--no-streaming",
    "--output-format",
    "--project",
    "--prompt",
    "--resume",
    "--root",
    "--run",
    "--time-limit",
    "--version",
    "--workspace",
    "-V",
}

_TUI_FLAGS = {
    "--no-web-autostart",
    "--url",
    "--use-global-opencode",
    "--web-timeout",
}


def _normalize_argv(argv: Sequence[str] | None) -> list[str]:
    if argv is None:
        return list(sys.argv[1:])
    return list(argv)


def _first_arg(args: Sequence[str]) -> str:
    if not args:
        return ""
    return str(args[0] or "").strip().lower()


def _routes_to_cli(args: Sequence[str]) -> bool:
    first = _first_arg(args)
    if not first:
        return False

    if first in _FORCE_CLI_ALIASES:
        return True
    if first in _FORCE_TUI_ALIASES:
        return False
    if first in _CLI_COMMANDS:
        return True

    if first.startswith("-"):
        if first in _TUI_FLAGS:
            return False
        if first in _CLI_FLAGS:
            return True
        # Preserve prior CLI behavior for unknown top-level flags.
        return True

    return False


def _strip_alias(args: Sequence[str]) -> list[str]:
    if not args:
        return []

    first = _first_arg(args)
    if first in _FORCE_TUI_ALIASES or first in _FORCE_CLI_ALIASES:
        return list(args[1:])
    return list(args)


def _to_exit_code(value: object) -> int:
    if isinstance(value, int):
        return value
    if value is None:
        return 0
    return 1


def main_cli(argv: Sequence[str] | None = None) -> int:
    """Run the headless Penguin CLI directly."""
    if argv is None:
        argv = sys.argv[1:]
    if _first_arg(argv) == "environment":
        from penguin.environments.cli import main as environment_main

        return environment_main(argv[1:])

    args = _normalize_argv(argv)
    if args[:2] in (["mcp", "login"], ["mcp", "logout"]):
        from penguin.integrations.mcp.login import main as login_main

        options = ["--logout"] if args[1] == "logout" else []
        return login_main([*options, *args[2:]])
    if args[:2] == ["project", "list"]:
        from penguin.cli.project_list import main as project_list_main

        return project_list_main(args[2:])
    if _first_arg(args) == "archive":
        from penguin.cli.archive import main as archive_main

        return archive_main(args[1:])
    if _first_arg(args) == "memory":
        from penguin.cli.memory import main as memory_main

        return memory_main(args[1:])
    if _first_arg(args) == "prompt":
        from penguin.cli.prompt_controls import main as prompt_main

        return prompt_main(args[1:])
    if _first_arg(args) == "agent" and len(args) > 1:
        from penguin.cli.agent_runtime import AGENT_RUNTIME_COMMANDS, main as agent_main

        if args[1] in AGENT_RUNTIME_COMMANDS:
            return agent_main(args[1:])
    if _first_arg(args) in _DAEMON_COMMANDS:
        from penguin.daemon.cli import main as daemon_main

        return daemon_main(args)

    # Optional integrations can emit diagnostics at import time. Keep them
    # separate from command results, including redirected JSON output.
    with redirect_stdout(sys.stderr):
        from .cli import app as cli_app

    try:
        first = _first_arg(args)
        local_prompt = first.startswith("-") and any(
            arg.partition("=")[0] in ("-p", "--prompt", "--run") for arg in args
        )
        if first == "mcp" or local_prompt:
            from penguin.integrations.mcp.operator import mcp_operator_scope

            with mcp_operator_scope():
                cli_app(args=list(args), prog_name="penguin-cli")
        else:
            cli_app(args=list(args), prog_name="penguin-cli")
    except SystemExit as exc:
        return _to_exit_code(exc.code)
    return 0


def main_tui(argv: Sequence[str] | None = None) -> int:
    """Run workspace onboarding when needed, then launch the Penguin TUI."""
    if _needs_tui_setup():
        try:
            result: dict[str, Any] = _run_tui_setup()
        except KeyboardInterrupt:
            print(
                "Setup interrupted. Run 'penguin config setup' when ready.",
                file=sys.stderr,
            )
            return 1
        except Exception as exc:
            print(f"Setup failed: {exc}", file=sys.stderr)
            return 1
        if not _setup_succeeded(result):
            error = (
                result.get("error", "Unknown setup error")
                if isinstance(result, dict)
                else "Unknown setup error"
            )
            print(f"Setup error: {error}", file=sys.stderr)
            return 1

    from .opencode_launcher import main as launcher_main

    return _to_exit_code(launcher_main(_normalize_argv(argv)))


def _needs_tui_setup() -> bool:
    """Return whether workspace onboarding must run before the TUI."""
    from penguin.setup import check_first_run

    return bool(check_first_run())


def _run_tui_setup() -> dict[str, Any]:
    """Run first-time workspace onboarding synchronously."""
    from penguin.setup import run_setup_wizard_sync

    return run_setup_wizard_sync()


def _setup_succeeded(result: dict[str, Any]) -> bool:
    return isinstance(result, dict) and not result.get("error")


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch `penguin` invocations to TUI or headless CLI."""
    args = _normalize_argv(argv)
    if _first_arg(args) == "acp":
        if len(args) > 1:
            print("Usage: penguin acp", file=sys.stderr)
            return 2
        try:
            from penguin.integrations.acp.server import main as acp_main
        except ImportError as exc:
            if exc.name == "acp" or (exc.name or "").startswith("acp."):
                print(
                    "ACP requires the optional extra: pip install 'penguin-ai[acp]'",
                    file=sys.stderr,
                )
                return 2
            raise
        return acp_main()
    first = _first_arg(args)

    if first in _FORCE_TUI_ALIASES:
        return main_tui(_strip_alias(args))
    if first in _FORCE_CLI_ALIASES:
        return main_cli(_strip_alias(args))
    if _routes_to_cli(args):
        return main_cli(args)
    return main_tui(args)


__all__ = ["main", "main_cli", "main_tui"]
