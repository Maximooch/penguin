"""One bounded, repeatable maintenance pass for an existing workspace."""

from __future__ import annotations

import os
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from penguin.daemon.state import Layout, exclusive, indirect

__all__ = ["maintain"]


def _session_stores(workspace: Path) -> list[Path]:
    root = workspace / "conversations"
    if indirect(root):
        raise ValueError("Unsafe conversations directory")
    if not root.is_dir():
        return []
    # Include existing agent stores, never unrelated nested project directories.
    stores = [root]
    for candidate in root.iterdir():
        if (
            not indirect(candidate)
            and candidate.is_dir()
            and (candidate / "session_index.json").is_file()
        ):
            stores.append(candidate)
    for directory in stores:
        if indirect(directory / "session_index.json"):
            raise ValueError("Unsafe session index")
    return stores


def _ledger_path(workspace: Path) -> Path | None:
    ledger = workspace / "runtime_events" / "runtime_events.db"
    override = os.getenv("PENGUIN_RUNTIME_EVENT_LEDGER_PATH")
    if override and Path(override).expanduser().absolute() != ledger:
        return None
    if indirect(ledger.parent) or any(
        indirect(ledger.with_name(ledger.name + suffix))
        for suffix in ("", "-wal", "-shm", "-journal")
    ):
        raise ValueError("Unsafe event ledger")
    return ledger if ledger.is_file() else None


def maintain(layout: Layout, *, dry_run: bool = False) -> dict[str, Any]:
    """Repair indexes and apply the existing ledger policy without model calls."""
    if not dry_run:
        layout.prepare()
    lock = (
        nullcontext() if dry_run else exclusive(layout.directory / "maintenance.lock")
    )
    with lock:
        stores = _session_stores(layout.workspace)
        ledger = _ledger_path(layout.workspace)
        summary = {
            "workspace": str(layout.workspace),
            "dry_run": dry_run,
            "stores": len(stores),
            "ledger_cleanup": ledger is not None,
        }
        if dry_run:
            return summary
        sessions = 0
        active = 0
        for directory in stores:
            from penguin.system.session_manager import SessionManager

            manager = SessionManager(str(directory), auto_save_interval=0)
            try:
                sessions += len(manager.session_index)
                for row in manager.session_index.values():
                    goal = row.get("_penguin_goal_v1")
                    if isinstance(goal, dict) and goal.get("status") == "active":
                        active += 1
            finally:
                manager.close()
        if ledger is not None:
            from penguin.system.runtime_event_ledger import (
                RuntimeEventLedger,
                policy_from_env,
            )

            try:
                RuntimeEventLedger(ledger, policy=policy_from_env()).cleanup()
            except sqlite3.Error as exc:
                raise RuntimeError(
                    "Unable to maintain the runtime event ledger"
                ) from exc
        return {**summary, "sessions": sessions, "active_goals": active}
