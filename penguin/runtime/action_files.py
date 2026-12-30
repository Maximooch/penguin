"""Compare an interrupted canonical edit without replaying or undoing writes."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .action_execution import current_dispatch
from .actions import ActionBlocked, resolve_action
from .persistence import append_event

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.storage import ProjectStorage

__all__ = [
    "FileObservation",
    "ensure_file_schema",
    "reconcile_files",
    "stage_edits",
]


@dataclass(frozen=True)
class FileObservation:
    """Compare expected and actual contents without publishing local paths."""

    position: int
    before: str | None
    after: str | None
    observed: str | None
    state: str
    checked_at: str


def ensure_file_schema(db: sqlite3.Connection) -> None:
    """Keep target paths private and store digests, never file contents."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS action_files (
            operation_id TEXT NOT NULL, position INTEGER NOT NULL,
            root_digest TEXT NOT NULL, target TEXT NOT NULL,
            before_digest TEXT, after_digest TEXT, observed_digest TEXT,
            state TEXT, checked_at TEXT, PRIMARY KEY(operation_id,position)
        )"""
    )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _root_id(root: Path) -> str:
    return _digest(os.fsencode(os.path.normcase(root)))


def _snapshot(path: Path, previous: str | None = None) -> str | None:
    if path.resolve() != path or path.is_symlink():
        raise ValueError("Changed file target")
    try:
        if not path.is_file():
            path.stat()
            raise ValueError("Expected a regular file")
        with path.open("rb") as handle:
            before = os.fstat(handle.fileno())
            if previous is not None:
                raw = handle.read()
                normalized = raw.decode("utf-8").replace("\r\n", "\n")
                if normalized.replace("\r", "\n") != previous:
                    raise ActionBlocked("file_changed_before_dispatch")
                digest = _digest(raw)
            else:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
        after = path.stat()
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size
            or path.resolve() != path
        ):
            raise ValueError("Changed file target")
        return digest
    except FileNotFoundError:
        return None


def stage_edits(
    changes: list[dict[str, Any]],
    workspace_root: str | Path | None,
    *,
    encoding: str = "utf-8",
) -> None:
    """Snapshot the real write plan after path validation and before any writes."""
    current = current_dispatch()
    if not current:
        return
    current.effect_started = True
    if not workspace_root:
        return
    root = Path(workspace_root).resolve()
    plan = []
    for position, change in enumerate(changes):
        target = Path(change["resolved_path"])
        if not target.is_relative_to(root):
            # A separately granted path cannot be re-read using project authority.
            return
        original = _snapshot(target, change.get("old_content"))
        if "existed_before" in change and (
            bool(change["existed_before"]) != (original is not None)
        ):
            raise ActionBlocked("file_changed_before_dispatch")
        value = change.get("new_content")
        expected = (
            _digest(value.replace("\n", os.linesep).encode(encoding))
            if isinstance(value, str)
            else None
        )
        plan.append(
            (
                current.operation_id,
                position,
                _root_id(root),
                str(target.relative_to(root)),
                original,
                expected,
            )
        )
    journal = current.journal
    with journal.storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = journal.require_dispatch(db, current.operation_id)
        if row["effect"] != "filesystem_mutation":
            return
        db.executemany(
            "INSERT INTO action_files(operation_id,position,root_digest,target,"
            "before_digest,after_digest) VALUES(?,?,?,?,?,?)",
            plan,
        )
        db.commit()


def _observe(root: Path, row: sqlite3.Row, at: str) -> FileObservation:
    path = root / row["target"]
    before, after = row["before_digest"], row["after_digest"]
    observed = None
    try:
        if not path.is_relative_to(root) or ".." in path.parts:
            raise ValueError("Outside the authorized root")
        observed = _snapshot(path)
        if observed == after:
            state = "after"
        elif observed == before:
            state = "before"
        else:
            state = "diverged"
    except (ValueError, OSError, RuntimeError):
        state = "unavailable"
    return FileObservation(row["position"], before, after, observed, state, at)


def reconcile_files(
    storage: ProjectStorage, run_id: str, operation_id: str, root: Path
) -> list[FileObservation]:
    """Use fresh operator authority. Only a complete after-state confirms success.

    The before-state can also mean a user reverted an edit. No comparison
    authorizes a write. Partial changes and unrelated edits retain their hold.
    """
    from penguin.project.runtime_jobs import TERMINAL_RUNTIME_JOB_STATUSES

    from .attempts import require_local_operator

    require_local_operator()
    root = root.resolve(strict=True)
    with storage._get_connection() as db:
        rows = db.execute(
            """SELECT f.*,r.status FROM action_files f
               JOIN run_actions a ON a.operation_id=f.operation_id
               JOIN runtime_jobs r ON r.job_id=a.run_id
               WHERE a.run_id=? AND a.operation_id=? AND a.review_required=1
               ORDER BY f.position""",
            (run_id, operation_id),
        ).fetchall()
    if (
        not rows
        or rows[0]["status"] not in TERMINAL_RUNTIME_JOB_STATUSES
        or any(row["root_digest"] != _root_id(root) for row in rows)
    ):
        raise ValueError("No pending edit in this project and Run")
    at = datetime.now(timezone.utc).isoformat()
    results = [_observe(root, row, at) for row in rows]
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM run_actions WHERE run_id=? AND operation_id=? "
            "AND review_required=1",
            (run_id, operation_id),
        ).fetchone():
            raise ValueError("This action is already settled")
        db.executemany(
            "UPDATE action_files SET observed_digest=?,state=?,checked_at=? "
            "WHERE operation_id=? AND position=?",
            [(v.observed, v.state, at, operation_id, v.position) for v in results],
        )
        states = {v.state for v in results}
        observed = next(iter(states)) if len(states) == 1 else "mixed"
        append_event(
            db, run_id, "action.files_checked", rows[0]["status"], at, observed
        )
        if observed == "after":
            resolve_action(db, run_id, operation_id, "applied", f"file_digests:{at}")
        db.commit()
    return results
