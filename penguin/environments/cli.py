"""Explicit checkout provisioning, run, review and disposal commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.environments import (
    EnvironmentFailure,
    EnvironmentManager,
    run_in_environment,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="penguin environment")
    parser.add_argument(
        "--workspace", type=Path, help="Penguin workspace owning these environments"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser(
        "create", help="Register a local directory or create a detached checkout"
    )
    create.add_argument("--directory", type=Path, default=Path.cwd())
    create.add_argument("--provider", choices=("local", "worktree"), default="local")
    actions.add_parser("list", help="List recent environments")
    for name in ("status", "handoff", "reconnect", "stop", "run"):
        command = actions.add_parser(name)
        command.add_argument("environment_id")
        if name == "stop":
            command.add_argument(
                "--remove",
                action="store_true",
                help="Only remove a clean managed worktree",
            )
        elif name == "run":
            command.add_argument("objective")
            command.add_argument("--max-iterations", type=int)
    return parser


async def _run(
    manager: EnvironmentManager, options: argparse.Namespace
) -> dict[str, Any]:
    from penguin.core import PenguinCore
    from penguin.core_runtime.session_lookup import iter_session_managers

    core = await PenguinCore.create(
        workspace_path=str(manager.store.workspace),
        show_progress=False,
    )
    try:
        return await run_in_environment(
            core,
            manager,
            options.environment_id,
            options.objective,
            max_iterations=options.max_iterations,
        )
    finally:
        for store in iter_session_managers(core.conversation_manager):
            close = getattr(store, "close", None)
            if callable(close):
                close()


def _workspace(requested: Path | None) -> Path:
    if requested:
        return requested.expanduser().resolve()
    if configured := os.environ.get("PENGUIN_WORKSPACE"):
        return Path(configured).expanduser().resolve()
    from penguin.config import get_workspace_root

    return get_workspace_root().resolve()


def main(argv: Sequence[str]) -> int:
    """Return JSON on success, a redacted operator error on failure."""
    try:
        options = _parser().parse_args(list(argv))
        manager = EnvironmentManager(_workspace(options.workspace))
        action = options.action
        output: Any
        if action == "create":
            output = manager.create(
                options.directory, provider=options.provider
            ).local_view()
        elif action == "list":
            output = [env.local_view() for env in manager.store.list()]
        elif action == "status":
            record = manager.recover(options.environment_id)
            output = {
                **record.local_view(),
                "events": manager.store.events(options.environment_id),
            }
        elif action == "handoff":
            output = manager.handoff(options.environment_id)
        elif action == "reconnect":
            output = manager.reconnect(options.environment_id).local_view()
        elif action == "stop":
            output = manager.stop(
                options.environment_id, remove=options.remove
            ).local_view()
        else:
            output = asyncio.run(_run(manager, options))
        print(json.dumps(output, ensure_ascii=True, default=str))
        if action == "run" and output["result"].get("status") not in {
            "completed",
            "pending_review",
        }:
            return 1
        return 0
    except SystemExit as exc:
        return int(exc.code or 0)
    except EnvironmentFailure as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Environment operation failed ({type(exc).__name__})", file=sys.stderr)
        return 1
