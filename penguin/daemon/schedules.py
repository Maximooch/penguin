"""Local schedule administration without starting a model or the daemon."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.daemon.state import indirect

if TYPE_CHECKING:
    import argparse

    from penguin.daemon.state import Layout
    from penguin.scheduler import ScheduledJob

__all__ = ["configure_schedule_command", "run_schedules", "schedule_command"]

_SPEC_LIMIT = 64 * 1024


async def run_schedules(core: Any, layout: Layout) -> None:
    """Stay dormant until the operator creates a schedule on this workspace."""
    database = layout.directory / "schedules.sqlite3"
    while not await asyncio.to_thread(database.exists):
        await asyncio.sleep(5)
    from penguin.scheduler import SchedulerService

    scheduler = SchedulerService(core.project_manager, layout, core=core)
    try:
        await scheduler.run()
    finally:
        scheduler.begin_shutdown()


def configure_schedule_command(command: str, parser: argparse.ArgumentParser) -> None:
    """Attach the options for one local scheduling command."""
    if command == "add":
        parser.add_argument(
            "--spec", type=Path, required=True, help="Approved JSON job"
        )
    elif command != "list":
        parser.add_argument("job_id")
    if command == "history":
        parser.add_argument("--limit", type=int, default=50)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate schedule fields")
    return data


def _read_spec(path: Path) -> ScheduledJob:
    from penguin.scheduler import ScheduledJob

    info = path.lstat()
    if indirect(path) or not stat.S_ISREG(info.st_mode) or info.st_size > _SPEC_LIMIT:
        raise ValueError("Use a regular JSON job file up to 64 KiB")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise ValueError("The schedule file changed before it could be opened")
        content = handle.read(_SPEC_LIMIT + 1)
    if len(content) > _SPEC_LIMIT:
        raise ValueError("Schedule input exceeds 64 KiB")
    try:
        data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=_object)
        return ScheduledJob(**data)
    except (UnicodeError, json.JSONDecodeError, RecursionError, TypeError) as exc:
        raise ValueError(
            "Expected a valid JSON schedule with all required fields"
        ) from exc


async def _control(args: argparse.Namespace, layout: Layout) -> dict[str, Any]:
    from penguin.project.manager import ProjectManager
    from penguin.scheduler import SchedulerService
    from penguin.scheduler.cadence import utc_seconds
    from penguin.scheduler.store import SchedulerStore
    from penguin.system.execution_context import get_current_execution_context

    if get_current_execution_context() is not None:
        raise PermissionError("Schedule commands require a local operator")

    if args.action == "list":
        return {"jobs": [asdict(item) for item in SchedulerStore(layout).list_jobs()]}
    if args.action == "history":
        history = SchedulerStore(layout).history(args.job_id, args.limit)
        return {"attempts": [asdict(item) for item in history]}
    if args.action == "add":
        job = _read_spec(args.spec)
        scheduler = SchedulerService(ProjectManager(layout.workspace), layout)
        return {"job_id": await scheduler.add_job(job), "scheduled": True}
    store = SchedulerStore(layout)
    if args.action == "remove":
        return {"job_id": args.job_id, "removed": store.remove(args.job_id)}
    if args.action not in ("pause", "resume"):
        raise ValueError("Unknown schedule operation")
    pause = args.action == "pause"
    store.pause(args.job_id, pause, utc_seconds(datetime.now(timezone.utc)))
    return {"job_id": args.job_id, "paused": pause}


def schedule_command(args: argparse.Namespace, layout: Layout) -> dict[str, Any]:
    """Keep prompts and credentials out of command output and error messages."""
    from penguin.project.exceptions import ProjectError

    try:
        return asyncio.run(_control(args, layout))
    except (ProjectError, sqlite3.Error) as exc:
        raise RuntimeError("The schedule or project database is unavailable") from exc
