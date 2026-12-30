#!/usr/bin/env -S uv run
"""Run Penguin as an MCP stdio server exposing safe read-only tools."""

from __future__ import annotations

import argparse
import asyncio
import sys

from penguin.config import config
from penguin.core_runtime.session_lookup import close_session_stores
from penguin.integrations.mcp.server import (
    MCPServerUnavailableError,
    build_penguin_mcp_server,
    configure_stdio_logging,
)
from penguin.tools.tool_manager import ToolManager


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Penguin's MCP stdio server.")
    parser.add_argument("--name", default="penguin", help="MCP server name")
    parser.add_argument(
        "--allow-tool",
        action="append",
        default=None,
        help="Tool/pattern to expose; repeatable. Defaults to safe read-only tools.",
    )
    parser.add_argument(
        "--deny-pattern",
        action="append",
        default=None,
        help="Tool/pattern to deny; repeatable. Defaults deny dangerous tools.",
    )
    parser.add_argument(
        "--no-pm-tools",
        action="store_true",
        help="Disable default Penguin PM MCP tools.",
    )
    parser.add_argument(
        "--no-blueprint-tools",
        action="store_true",
        help="Disable default Penguin Blueprint MCP tools.",
    )
    parser.add_argument(
        "--no-resources",
        action="store_true",
        help="Disable MCP resources. Prompts remain controlled separately.",
    )
    parser.add_argument(
        "--no-prompts",
        action="store_true",
        help="Disable MCP prompts.",
    )
    parser.add_argument(
        "--no-session-tools",
        action="store_true",
        help="Disable default-on session/artifact/checkpoint read tools.",
    )
    parser.add_argument(
        "--allow-checkpoint-restore",
        metavar="SESSION_ID",
        help="Allow a trusted stdio host to confirm restores for one local session.",
    )
    parser.add_argument(
        "--allow-runtime-tools",
        action="store_true",
        help="Expose opt-in RunMode, ITUV and enabled read-only workflow tools.",
    )
    parser.add_argument(
        "--workflow-session",
        help="Select an existing local source session for approved dynamic audits.",
    )
    parser.add_argument(
        "--minimal-core",
        action="store_true",
        help="Use a bare ToolManager only; PM tools require full PenguinCore.",
    )
    args = parser.parse_args()
    if args.allow_checkpoint_restore is not None:
        from penguin.system.session_paths import is_session_id

        if (
            args.minimal_core
            or args.no_session_tools
            or not is_session_id(args.allow_checkpoint_restore)
            or args.workflow_session not in (None, args.allow_checkpoint_restore)
        ):
            parser.error(
                "--allow-checkpoint-restore requires full Core, session tools "
                "and one valid local session shared by any dynamic audit."
            )
    if args.workflow_session is not None:
        from penguin.system.session_paths import is_session_id

        if not args.allow_runtime_tools or args.minimal_core:
            parser.error(
                "--workflow-session requires --allow-runtime-tools and full Core"
            )
        if not is_session_id(args.workflow_session):
            parser.error("--workflow-session requires a valid local session ID")
    return args


async def _serve(args: argparse.Namespace) -> None:
    core = None
    if args.minimal_core:
        tool_manager = ToolManager(
            config, lambda *_args, **_kwargs: None, fast_startup=True
        )
    else:
        from penguin.core import PenguinCore

        core = await PenguinCore.create(show_progress=False, fast_startup=True)
        tool_manager = core.tool_manager

    try:
        selected = args.workflow_session or args.allow_checkpoint_restore
        if selected is not None:
            if not core or not core.conversation_manager.load(
                selected, require_existing_session=True
            ):
                raise SystemExit("Selected MCP session is unavailable.")
        await _run_stdio(args, tool_manager, core)
    finally:
        if core is not None:
            from penguin.multi.controller import shutdown_agent_trees

            try:
                await shutdown_agent_trees(core)
            finally:
                close_session_stores(core)


async def _run_stdio(
    args: argparse.Namespace, tool_manager: ToolManager, core: object | None
) -> None:
    expose_pm_tools = not args.no_pm_tools and not args.minimal_core

    server = build_penguin_mcp_server(
        tool_manager,
        name=args.name,
        allow_tools=args.allow_tool,
        deny_patterns=args.deny_pattern,
        core=core,
        expose_pm_tools=expose_pm_tools,
        expose_blueprint_tools=not args.no_blueprint_tools,
        expose_runtime_tools=args.allow_runtime_tools,
        expose_session_tools=not args.no_session_tools,
        checkpoint_restore_session=args.allow_checkpoint_restore,
        expose_resources=not args.no_resources,
        expose_prompts=not args.no_prompts,
    )
    await server.create_fastmcp().run_stdio_async()


def main() -> None:
    """Run Core and all managed children on the same stdio event loop."""
    args = parse_args()
    configure_stdio_logging()
    try:
        asyncio.run(_serve(args))
    except MCPServerUnavailableError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
