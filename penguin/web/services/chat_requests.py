"""Durable acceptance receipts for Link chat requests.

An accepted identity never expires. A verified owner crash settles the request
as interrupted with an unknown outcome, without re-executing any work.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import sqlite3
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from penguin.system.task_cancellation import (
    AbortReason,
    CancellationTrackingTask,
    abort_task,
    preserve_cancellation,
    task_abort_reason,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "ChatRequestStore",
    "execute_chat_request",
    "get_chat_request_store",
    "request_fingerprint",
    "runtime_instance_id",
    "stop_chat_requests",
]

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task[dict[str, Any]]] = set()
_HEARTBEAT_INTERVAL = 5.0
_HEARTBEAT_TIMEOUT = 30.0
_runtime_id_lock = Lock()


@lru_cache(maxsize=1)
def _runtime_id_for_pid(pid: int) -> str:
    """Give a forked worker its own opaque identity."""
    return uuid4().hex


def runtime_instance_id() -> str:
    """Identify this serving process without exposing its host or PID."""
    # lru_cache permits concurrent first calls to compute different values.
    with _runtime_id_lock:
        return _runtime_id_for_pid(os.getpid())


def _owner_host() -> str:
    """Avoid probing a PID from another container on a shared Linux host."""
    host = socket.gethostname()
    if os.name != "posix":
        return host
    try:
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        return host
    return f"{host}/{namespace}"


def _owner_exited(row: sqlite3.Row) -> bool:
    """Confirm a stale claim's owner has exited in our local PID namespace.

    A missed heartbeat can mean an overloaded event loop. Unknown hosts, legacy
    rows, inaccessible processes and live PIDs are deliberately inconclusive.
    """
    heartbeat = row["heartbeat"]
    pid = row["owner_pid"]
    if (
        not isinstance(heartbeat, (int, float))
        or time.time() - heartbeat < _HEARTBEAT_TIMEOUT
        or row["owner_host"] != _owner_host()
        or not row["owner_id"]
        or row["owner_id"] == runtime_instance_id()
        or not isinstance(pid, int)
        or not 0 < pid <= 2**31 - 1
    ):
        return False
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a process on Windows.
        import psutil

        try:
            return not psutil.pid_exists(pid)
        except (psutil.Error, OSError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def request_fingerprint(payload: dict[str, Any]) -> str:
    """Bind observers and acceptance to the same complete admission payload."""
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


class ChatRequestStore:
    """Persist request identity and results with cross-process uniqueness."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS chat_request_cancellations ("
                "session_id TEXT NOT NULL, request_id TEXT NOT NULL, "
                "PRIMARY KEY (session_id, request_id))"
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS chat_request_owners (
                    session_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    owner_host TEXT NOT NULL,
                    owner_pid INTEGER NOT NULL,
                    heartbeat REAL NOT NULL,
                    PRIMARY KEY (session_id, request_id)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS chat_requests (
                    session_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    response TEXT,
                    http_error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (session_id, request_id)
                )"""
            )
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(chat_requests)")
            }
            if "http_error" not in columns:
                try:
                    db.execute("ALTER TABLE chat_requests ADD COLUMN http_error TEXT")
                except sqlite3.OperationalError:
                    # Another process may have migrated this version-1 store.
                    columns = {
                        row["name"]
                        for row in db.execute("PRAGMA table_info(chat_requests)")
                    }
                    if "http_error" not in columns:
                        raise

    def _connect(self) -> sqlite3.Connection:
        """Open a short-lived connection with durable SQLite commits."""
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous = FULL")
        return db

    def accept(
        self,
        session_id: str,
        request_id: str,
        payload: dict[str, Any],
        validate_new: Callable[[], None] | None = None,
    ) -> bool:
        """Claim new work or atomically record its pre-dispatch cancellation.

        Args:
            session_id: Exact provider session identity.
            request_id: Durable request identity within the session.
            payload: Request fields used to detect conflicting reuse.
            validate_new: Admission check for new work only. An exception rolls
                back the claim, leaving earlier receipts and cancellations intact.

        Returns:
            True only for new work that was not already cancelled.

        Raises:
            HTTPException: The identity was used with a different payload.
        """
        fingerprint = request_fingerprint(payload)
        with closing(self._connect()) as db, db:
            inserted = db.execute(
                "INSERT INTO chat_requests (session_id, request_id, fingerprint) "
                "VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (session_id, request_id, fingerprint),
            ).rowcount
            row = db.execute(
                "SELECT fingerprint FROM chat_requests "
                "WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            ).fetchone()
            if row["fingerprint"] != fingerprint:
                raise HTTPException(409, "CHAT_REQUEST_IDEMPOTENCY_CONFLICT")
            # The INSERT holds the write lock through this check and completion.
            # Only new claims are safe to stop here; existing owners may have run.
            if (
                inserted == 1
                and db.execute(
                    "SELECT 1 FROM chat_request_cancellations "
                    "WHERE session_id=? AND request_id=?",
                    (session_id, request_id),
                ).fetchone()
            ):
                db.execute(
                    "UPDATE chat_requests SET response=? "
                    "WHERE session_id=? AND request_id=?",
                    (json.dumps(stopped_response(session_id)), session_id, request_id),
                )
                return False
            if not inserted:
                return False
            if validate_new is not None:
                validate_new()
            db.execute(
                "INSERT INTO chat_request_owners VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    request_id,
                    runtime_instance_id(),
                    _owner_host(),
                    os.getpid(),
                    time.time(),
                ),
            )
            return True

    def heartbeat(self, session_id: str, request_id: str) -> None:
        """Refresh only the active claim owned by this process."""
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE chat_request_owners SET heartbeat=? "
                "WHERE session_id=? AND request_id=? AND owner_id=?",
                (time.time(), session_id, request_id, runtime_instance_id()),
            )

    def complete(
        self,
        session_id: str,
        request_id: str,
        response: dict[str, Any],
        *,
        http_error: dict[str, Any] | None = None,
    ) -> None:
        """Persist the first authoritative HTTP result without overwriting it."""
        encoded = json.dumps(jsonable_encoder(response), allow_nan=False)
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE chat_requests SET response=?, http_error=?, "
                "updated_at=CURRENT_TIMESTAMP "
                "WHERE session_id=? AND request_id=? AND response IS NULL",
                (
                    encoded,
                    json.dumps(http_error) if http_error else None,
                    session_id,
                    request_id,
                ),
            )
            db.execute(
                "DELETE FROM chat_request_owners WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            )

    def _settle_interruption(
        self, session_id: str, request_id: str, observed: sqlite3.Row
    ) -> sqlite3.Row:
        """Conditionally settle the exact dead claim observed before the probe."""
        response = {
            "session_id": session_id,
            "response": "",
            "action_results": [],
            "status": "interrupted",
            "outcome_unknown": True,
            "recoverable": False,
        }
        with closing(self._connect()) as db, db:
            # Never race an authoritative completion or a later heartbeat.
            deleted = db.execute(
                "DELETE FROM chat_request_owners WHERE session_id=? AND request_id=? "
                "AND owner_id=? AND heartbeat=?",
                (session_id, request_id, observed["owner_id"], observed["heartbeat"]),
            ).rowcount
            if deleted:
                db.execute(
                    "UPDATE chat_requests SET response=?, updated_at=CURRENT_TIMESTAMP "
                    "WHERE session_id=? AND request_id=? AND response IS NULL",
                    (json.dumps(response), session_id, request_id),
                )
            return db.execute(
                "SELECT response, http_error FROM chat_requests "
                "WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            ).fetchone()

    def receipt_state(
        self, session_id: str, request_id: str, fingerprint: str
    ) -> str | None:
        """Check exact accepted ownership without loading or exposing the answer."""
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT response IS NULL AS pending FROM chat_requests
                   WHERE session_id = ? AND request_id = ? AND fingerprint = ?""",
                (session_id, request_id, fingerprint),
            ).fetchone()
        if row is None:
            return None
        return "accepted" if row["pending"] else "completed"

    def lookup(self, session_id: str, request_id: str) -> dict[str, Any]:
        """Read a receipt and reconcile a verified crash without releasing its ID."""
        with closing(self._connect()) as db:
            # Read acceptance and the tombstone from one snapshot. Otherwise a
            # concurrent accept could be mistaken for never-started work.
            db.execute("BEGIN")
            row = db.execute(
                "SELECT response, http_error, owner_id, owner_host, "
                "owner_pid, heartbeat FROM chat_requests "
                "LEFT JOIN chat_request_owners USING (session_id, request_id) "
                "WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            ).fetchone()
            if row is None:
                cancelled = db.execute(
                    "SELECT 1 FROM chat_request_cancellations "
                    "WHERE session_id=? AND request_id=?",
                    (session_id, request_id),
                ).fetchone()
                if cancelled:
                    return {
                        "state": "completed",
                        "response": stopped_response(session_id),
                    }
                return {"state": "absent"}
        if row["response"] is None and _owner_exited(row):
            row = self._settle_interruption(session_id, request_id, row)
        if row["response"] is None:
            return {"state": "accepted"}
        receipt = {"state": "completed", "response": json.loads(row["response"])}
        if row["http_error"] is not None:
            receipt["http_error"] = json.loads(row["http_error"])
        return receipt

    def is_cancelled(self, session_id: str, request_id: str) -> bool:
        """Read cancellation intent for this request, including delayed dispatches."""
        with closing(self._connect()) as db:
            return (
                db.execute(
                    "SELECT 1 FROM chat_request_cancellations "
                    "WHERE session_id=? AND request_id=?",
                    (session_id, request_id),
                ).fetchone()
                is not None
            )

    def cancel(self, session_id: str, request_id: str) -> dict[str, Any]:
        """Persist a request tombstone and return its current execution receipt.

        Args:
            session_id: Exact provider session identity.
            request_id: Exact durable request identity, never a session-wide abort.

        Returns:
            The receipt. Accepted work remains nonterminal until its owner stops.
        """
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO chat_request_cancellations VALUES (?, ?) "
                "ON CONFLICT DO NOTHING",
                (session_id, request_id),
            )
        return self.lookup(session_id, request_id)


def stopped_response(session_id: str) -> dict[str, Any]:
    """Return the existing stopped-result contract for a cancelled request."""
    return {
        "response": "",
        "action_results": [],
        "aborted": True,
        "status": "stopped",
        "abort_reason": AbortReason.USER_INTERRUPTED.value,
        "session_id": session_id,
    }


async def stop_chat_requests(timeout: float = 5.0) -> None:
    """Stop in-flight durable requests at shutdown and wait for their receipts.

    Each request records a stopped result with the ``server_shutdown`` reason,
    so its receipt is final instead of staying accepted after the process exits.
    A request still running after ``timeout`` keeps its accepted receipt.
    """
    running = [task for task in _tasks if not task.done()]
    for task in running:
        abort_task(task, AbortReason.SERVER_SHUTDOWN)
    if not running:
        return
    _done, pending = await asyncio.wait(running, timeout=timeout)
    if pending:
        logger.warning(
            "%s durable chat requests did not stop within %ss; their receipts "
            "stay accepted",
            len(pending),
            timeout,
        )


def get_chat_request_store(core: Any) -> ChatRequestStore:
    """Resolve durable storage from the runtime workspace, not request paths."""
    from penguin.config import WORKSPACE_PATH

    workspace = getattr(getattr(core, "config", None), "workspace_path", None)
    return ChatRequestStore(Path(workspace or WORKSPACE_PATH) / "chat-requests.sqlite3")


async def execute_chat_request(
    get_store: Callable[[], ChatRequestStore],
    session_id: str,
    request_id: str,
    payload: dict[str, Any],
    execute: Callable[[], Awaitable[dict[str, Any]]],
    *,
    validate_new: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Execute only the durable claim winner, independent of HTTP observation."""

    async def run() -> dict[str, Any]:
        # Own initialization and acceptance before either can yield. A lost HTTP
        # observer must not strand a committed claim before execution starts.
        store = await asyncio.to_thread(get_store)
        if not await asyncio.to_thread(
            store.accept, session_id, request_id, payload, validate_new
        ):
            receipt = await asyncio.to_thread(store.lookup, session_id, request_id)
            if receipt["state"] == "completed":
                if "http_error" in receipt:
                    raise HTTPException(
                        status_code=receipt["http_error"]["status_code"],
                        detail=receipt["response"]["detail"],
                        headers=receipt["http_error"]["headers"],
                    )
                return receipt["response"]
            return {
                "status": "recovering",
                "request_state": "accepted",
                "session_id": session_id,
            }

        task = asyncio.current_task()
        assert isinstance(task, CancellationTrackingTask)
        preserve_cancellation.set(True)
        failure: HTTPException | None = None
        if await asyncio.to_thread(store.is_cancelled, session_id, request_id):
            response = stopped_response(session_id)
            await asyncio.to_thread(store.complete, session_id, request_id, response)
            return response

        async def watch_cancellation() -> None:
            # This is a cross-process intent poll, not an execution timeout.
            next_heartbeat = time.monotonic() + _HEARTBEAT_INTERVAL
            while True:
                try:
                    if await asyncio.to_thread(
                        store.is_cancelled, session_id, request_id
                    ):
                        abort_task(task, AbortReason.USER_INTERRUPTED)
                        return
                    if time.monotonic() >= next_heartbeat:
                        await asyncio.to_thread(store.heartbeat, session_id, request_id)
                        next_heartbeat = time.monotonic() + _HEARTBEAT_INTERVAL
                except sqlite3.OperationalError:
                    logger.warning(
                        "Cannot poll durable chat request, retrying", exc_info=True
                    )
                await asyncio.sleep(0.25)

        watcher = asyncio.create_task(watch_cancellation())
        try:
            response = await task.run_child(execute)
        except HTTPException as exc:
            failure = exc
            response = {"detail": exc.detail}
        except asyncio.CancelledError:
            if task_abort_reason(task) is None:
                raise
            response = {}
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        reason = task_abort_reason(task)
        if reason is not None:
            failure = None
            response = {**stopped_response(session_id), "abort_reason": reason.value}
        elif task.cancellation_requested:
            # core.process may swallow CancelledError. Shutdown is still uncertain.
            raise asyncio.CancelledError
        # Cancelling this await cannot stop a write already running in a thread.
        # The classified result may still commit; lookup remains authoritative.
        await asyncio.to_thread(
            store.complete,
            session_id,
            request_id,
            response,
            http_error=(
                {"status_code": failure.status_code, "headers": failure.headers}
                if failure
                else None
            ),
        )
        if failure:
            raise failure
        return response

    task = CancellationTrackingTask(
        run(), name=f"chat-request:{session_id}:{request_id}"
    )
    _tasks.add(task)

    def finished(done: asyncio.Task[dict[str, Any]]) -> None:
        _tasks.discard(done)
        if (
            not done.cancelled()
            and done.exception() is not None
            and not isinstance(done.exception(), HTTPException)
        ):
            logger.error(
                "Durable chat request failed; inspect its receipt state",
                exc_info=done.exception(),
            )

    task.add_done_callback(finished)
    return await asyncio.shield(task)
