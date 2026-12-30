"""Keep invocation identity separate from repeated output and repeated intent.

A receipt proves admission, never that a command succeeded. A crash between
admission and completion leaves an unknown outcome that requires inspection.
No arguments, output, session names or provider identifiers go into SQLite.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.tools.runtime import (
    ORDERED_TOOL_BATCH_NAME,
    ToolCall,
    ToolResult,
    hash_tool_arguments,
    parse_ordered_tool_batch_plan,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "DELIVERY_STALL_NOTES",
    "DeliveryPlan",
    "ToolDeliveries",
    "delivery_problem",
    "plan_deliveries",
]

logger = logging.getLogger(__name__)

_NOTES = {
    "completed": (
        "An invocation in this batch already finished. Use the original "
        "tool result or inspect the current state. The batch did not run again."
    ),
    "unknown": (
        "This invocation was already admitted and its outcome is unknown. "
        "Inspect the prior process or target before deciding whether to retry."
    ),
    "conflict": (
        "The provider reused a tool call ID for different work. The batch was "
        "stopped before dispatch. Inspect prior outcomes and use fresh call IDs."
    ),
    "unavailable": (
        "Penguin could not verify the invocation history. No new tool was "
        "dispatched. Check session storage before continuing."
    ),
}
DELIVERY_STALL_NOTES = {f"tool_delivery_{key}": note for key, note in _NOTES.items()}


def delivery_problem(results: list[Any]) -> str | None:
    """Recognize runtime control records separately from tool payload fields."""
    if len(results) != 1 or not isinstance(results[0], dict):
        return None
    result = results[0]
    if result.get("action") != "tool_delivery":
        return None
    reason = f"tool_delivery_{result.get('delivery_state')}"
    return reason if reason in DELIVERY_STALL_NOTES else None


def _digest(*values: str) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode()).hexdigest()


def _signature(call: ToolCall) -> str:
    return _digest(call.name, hash_tool_arguments(call.arguments))


@dataclass(frozen=True)
class DeliveryPlan:
    """New work or a delivery problem that stops this entire batch."""

    calls: list[ToolCall]
    blocked: list[dict[str, Any]]


def _blocked(call: ToolCall, reason: str) -> DeliveryPlan:
    return DeliveryPlan(
        [],
        [
            {
                "action": "tool_delivery",
                "tool": call.name,
                "status": "error",
                "tool_call_id": call.id,
                "delivery_state": reason,
                "result": _NOTES[reason],
            }
        ],
    )


class ToolDeliveries:
    """Check durable admission within the active conversation's storage root."""

    def __init__(self, session: Any, directory: Path | None = None) -> None:
        """Bind receipts to the supplied session without using global paths."""
        self.session = session
        self._path = directory / ".tool-delivery.sqlite3" if directory else None

    @classmethod
    def for_conversation(cls, conversation: Any) -> ToolDeliveries | None:
        """Use a real managed session when available, including restored history."""
        from penguin.system.state import Session

        session = getattr(conversation, "session", None)
        if not isinstance(session, Session):
            return None
        manager = getattr(conversation, "session_manager", None)
        directory = getattr(manager, "base_path", None)
        return cls(session, directory if isinstance(directory, Path) else None)

    def _key(self, call_id: str) -> str:
        return _digest(self.session.id, call_id)

    @staticmethod
    def interrupted(call: ToolCall) -> list[dict[str, Any]]:
        """Expose uncertainty if the runtime loses the batch after admission."""
        return _blocked(call, "unknown").blocked

    def previous(self, calls: list[ToolCall]) -> DeliveryPlan | None:
        """Recognize older or transferred session records without trusting output."""
        by_id = {call.id: call for call in calls}
        complete = {
            record["call_id"]: record
            for record in self.session.tool_result_records
            if record.get("call_id") in by_id
        }
        previous = None
        for record in self.session.tool_call_records:
            call = by_id.get(record.get("call_id"))
            if call is None:
                continue
            if record.get("name") != call.name or record.get(
                "arguments_hash"
            ) != hash_tool_arguments(call.arguments):
                return _blocked(call, "conflict")
            if call.id not in complete:
                return _blocked(call, "unknown")
            previous = call
        for call_id, result in complete.items():
            call = by_id[call_id]
            if result.get("status") in {"unknown", "interrupted", "running", "queued"}:
                return _blocked(call, "unknown")
            if result.get("name") != call.name or result.get(
                "arguments_hash"
            ) != hash_tool_arguments(call.arguments):
                return _blocked(call, "conflict")
            previous = call
        return _blocked(previous, "completed") if previous else None

    def _open(self) -> sqlite3.Connection:
        assert self._path is not None
        for suffix in ("", "-journal", "-shm", "-wal"):
            candidate = self._path.with_name(self._path.name + suffix)
            if candidate.is_symlink() or (
                candidate.exists() and candidate.stat().st_nlink != 1
            ):
                raise OSError("Unsafe tool receipt path")
        return sqlite3.connect(self._path, timeout=3.0)

    def recorded_claims(self, signatures: dict[str, tuple[str, str]]) -> set[str]:
        """Check prior exact admissions without claiming or finishing any new work."""
        if not signatures or self._path is None or not self._path.exists():
            return set()
        claimed: set[str] = set()
        with closing(self._open()) as db:
            for call_id, (name, arguments_hash) in signatures.items():
                row = db.execute(
                    "SELECT signature FROM deliveries WHERE id = ?",
                    (self._key(call_id),),
                ).fetchone()
                if row is None:
                    continue
                if row[0] != _digest(name, arguments_hash):
                    raise ValueError("Conflicting background tool admission")
                claimed.add(call_id)
        return claimed

    def _admit(self, calls: list[ToolCall]) -> DeliveryPlan:
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS deliveries ("
                "id TEXT PRIMARY KEY, signature TEXT NOT NULL, "
                "finished INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID"
            )
            rows = []
            previous = None
            for call in calls:
                key, signature = self._key(call.id), _signature(call)
                row = db.execute(
                    "SELECT signature, finished FROM deliveries WHERE id = ?", (key,)
                ).fetchone()
                if row is None:
                    rows.append((key, signature))
                    continue
                if row[0] != signature:
                    return _blocked(call, "conflict")
                if not row[1]:
                    return _blocked(call, "unknown")
                previous = call
            if previous:
                # Never partially repeat an ordered batch or attach its old
                # output to a different assistant message.
                return _blocked(previous, "completed")
            db.executemany("INSERT INTO deliveries (id, signature) VALUES (?, ?)", rows)
        return DeliveryPlan(calls, [])

    async def admit(self, calls: list[ToolCall]) -> DeliveryPlan:
        """Claim every call or none, before dispatch or transcript mutation."""
        prior = self.previous(calls)
        if prior:
            return prior
        if self._path is None:
            return DeliveryPlan(calls, [])
        try:
            return await asyncio.to_thread(self._admit, calls)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Tool admission failed (%s)", type(exc).__name__)
            return _blocked(calls[0], "unavailable")

    def _finish(self, keys: list[tuple[str]]) -> None:
        with closing(self._open()) as db, db:
            db.executemany("UPDATE deliveries SET finished = 1 WHERE id = ?", keys)

    async def finish(self, results: Iterable[ToolResult]) -> None:
        """Only mark delivered outcomes after their transcript hooks succeed."""
        if self._path is None:
            return
        keys = [(self._key(result.call_id),) for result in results]
        try:
            await asyncio.to_thread(self._finish, keys)
        except (OSError, sqlite3.Error) as exc:
            # Admission remains durable and continues to block re-execution.
            logger.warning("Tool outcome checkpoint failed (%s)", type(exc).__name__)


async def plan_deliveries(
    calls: list[ToolCall],
    *,
    deliveries: ToolDeliveries | None = None,
    prefetched_calls: dict[str, ToolCall] | None = None,
    max_calls: int | None = None,
) -> DeliveryPlan:
    """Collapse exact repeats and reject conflicting IDs before building ID maps."""
    unique: dict[str, ToolCall] = {}
    for call in calls:
        eager = (prefetched_calls or {}).get(call.id)
        if eager is not None and _signature(eager) != _signature(call):
            return _blocked(call, "conflict")
        previous = unique.setdefault(call.id, call)
        if previous is not call and _signature(previous) != _signature(call):
            return _blocked(call, "conflict")
    selected = list(unique.values())
    if max_calls is not None:
        selected = selected[: max(0, max_calls)]
    for call in selected:
        if call.name == ORDERED_TOOL_BATCH_NAME:
            children = parse_ordered_tool_batch_plan(call).tool_calls
            if any(child.id in unique for child in children):
                return _blocked(call, "conflict")
    if not selected or deliveries is None:
        return DeliveryPlan(selected, [])
    return await deliveries.admit(selected)
