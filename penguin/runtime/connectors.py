"""Opt-in keyed recipients. Generic tools and webhooks have no retry guarantee."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, Protocol

from penguin.system.process_owner import local_process_owner, owner_has_exited

from .action_execution import current_dispatch, reject_dispatch
from .actions import ActionBlocked, resolve_action
from .persistence import append_event

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.storage import ProjectStorage

__all__ = [
    "Capabilities",
    "KeyedConnector",
    "Receipt",
    "ensure_connector_schema",
    "reconcile_connector",
    "send_with_receipt",
]


@dataclass(frozen=True)
class Capabilities:
    """Trusted adapter contract. Scope includes recipient, account and principal."""

    scope: str
    lookup: bool = False
    receipts: bool = False
    retry_seconds: int = 0

    def __post_init__(self) -> None:
        if (
            not isinstance(self.scope, str)
            or not self.scope.strip()
            or type(self.retry_seconds) is not int
        ):
            raise ValueError("Declare a scope and integer retry window")
        if type(self.lookup) is not bool or type(self.receipts) is not bool:
            raise ValueError("Declare boolean lookup and receipt capabilities")
        if self.retry_seconds < 0 or (
            self.retry_seconds and not (self.lookup and self.receipts)
        ):
            raise ValueError("Retries require lookup, receipts and a positive window")

    @property
    def identity(self) -> str:
        """Bind guarantees to an opaque trusted scope, never a model argument."""
        return hashlib.sha256(self.scope.encode()).hexdigest()


@dataclass(frozen=True)
class Receipt:
    """A recipient observation bound to this exact operation and payload."""

    operation_id: str
    payload_digest: str
    outcome: Literal["applied", "absent", "unknown"]
    reference: str | None = None

    def validate(self, operation_id: str, digest: str) -> None:
        """Reject unrelated responses, including empty acknowledgements."""
        if (
            self.operation_id != operation_id
            or self.payload_digest != digest
            or self.outcome not in {"applied", "absent", "unknown"}
            or (self.outcome == "applied" and not (self.reference or "").strip())
        ):
            raise ActionBlocked("invalid_connector_receipt")


class KeyedConnector(Protocol):
    """Trusted code must actually propagate the key and check current authority."""

    capabilities: Capabilities

    async def authorize(
        self, operation_id: str, payload: bytes, *, write: bool
    ) -> bool:
        """Check current permission for exactly this recipient and payload."""
        ...

    async def send(self, operation_id: str, payload: bytes) -> Receipt:
        """Use operation_id as the recipient's idempotency key."""
        ...

    async def lookup(self, operation_id: str, payload_digest: str) -> Receipt:
        """Report absence only when authoritative. Timeouts mean unknown."""
        ...


def ensure_connector_schema(db: sqlite3.Connection) -> None:
    """Persist retry guarantees before the initial call, never request bodies."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS action_connectors (
            operation_id TEXT PRIMARY KEY, identity TEXT NOT NULL,
            payload_digest TEXT NOT NULL, started REAL NOT NULL,
            lookup INTEGER NOT NULL, retry_seconds INTEGER NOT NULL,
            receipt_digest TEXT, retried_at REAL, retry_owner TEXT
        )"""
    )


def _proof(receipt: Receipt) -> str:
    return hashlib.sha256((receipt.reference or "").encode()).hexdigest()


def _validate_observation(
    connector: KeyedConnector,
    expected: Capabilities,
    receipt: Receipt,
    operation_id: str,
    digest: str,
) -> None:
    """A connector may switch accounts while a remote operation is in flight."""
    if expected != connector.capabilities:
        raise ActionBlocked("connector_changed")
    if not isinstance(receipt, Receipt):
        raise ActionBlocked("invalid_connector_receipt")
    receipt.validate(operation_id, digest)


async def send_with_receipt(connector: KeyedConnector, payload: bytes) -> Receipt:
    """Dispatch once inside a tracked tool under the original permission checks."""
    current = current_dispatch()
    caps = connector.capabilities
    if current is None or not caps.receipts or not isinstance(payload, bytes):
        raise ActionBlocked("connector_requires_tracked_receipts")
    op = current.operation_id
    digest = hashlib.sha256(payload).hexdigest()
    if await connector.authorize(op, payload, write=True) is not True:
        reject_dispatch()
        raise PermissionError("Connector permission denied")
    journal = current.journal

    def register() -> None:
        with journal.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = journal.require_dispatch(db, op)
            if row["effect"] not in {"external_mutation", "unknown"}:
                raise ActionBlocked("unexpected_connector_effect")
            db.execute(
                "INSERT INTO action_connectors(operation_id,identity,payload_digest,"
                "started,lookup,retry_seconds) VALUES(?,?,?,?,?,?)",
                (
                    op,
                    caps.identity,
                    digest,
                    time.time(),
                    caps.lookup,
                    caps.retry_seconds,
                ),
            )
            db.commit()

    await asyncio.to_thread(register)
    if caps != connector.capabilities:
        raise ActionBlocked("connector_changed")
    current.effect_started = True
    receipt = await connector.send(op, payload)
    _validate_observation(connector, caps, receipt, op, digest)
    if receipt.outcome != "applied":
        raise ActionBlocked("missing_connector_receipt")

    def remember() -> None:
        with journal.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            journal.require_dispatch(db, op)
            db.execute(
                "UPDATE action_connectors SET receipt_digest=? WHERE operation_id=?",
                (_proof(receipt), op),
            )
            db.commit()

    await asyncio.to_thread(remember)
    return receipt


def _match(
    db: sqlite3.Connection, run_id: str, op: str, caps: Capabilities, digest: str
) -> sqlite3.Row:
    from penguin.project.runtime_jobs import TERMINAL_RUNTIME_JOB_STATUSES

    row = db.execute(
        """SELECT c.*,r.status FROM action_connectors c
           JOIN run_actions a ON a.operation_id=c.operation_id
           JOIN runtime_jobs r ON r.job_id=a.run_id
           WHERE a.run_id=? AND a.operation_id=? AND a.review_required=1""",
        (run_id, op),
    ).fetchone()
    if (
        not row
        or row["status"] not in TERMINAL_RUNTIME_JOB_STATUSES
        or row["identity"] != caps.identity
        or row["payload_digest"] != digest
        or not caps.receipts
    ):
        raise ValueError("No matching unresolved connector action")
    if row["retry_owner"] and not owner_has_exited(json.loads(row["retry_owner"])):
        raise ActionBlocked("connector_retry_in_flight")
    return row


async def reconcile_connector(
    storage: ProjectStorage,
    run_id: str,
    operation_id: str,
    connector: KeyedConnector,
    payload: bytes,
    *,
    retry: bool = False,
) -> str:
    """Look up a settled operation. Only an authorized, bounded replay may send.

    A lost retry acknowledgement can still be looked up. The replay slot is
    consumed before I/O, so another recovery cannot send a third request.
    """
    from .attempts import require_local_operator

    require_local_operator()
    if type(retry) is not bool:
        raise ValueError("Expected a boolean retry flag")
    caps = connector.capabilities
    if not isinstance(payload, bytes):
        raise ValueError("Supply the original immutable payload")
    op = operation_id
    digest = hashlib.sha256(payload).hexdigest()

    def inspect() -> sqlite3.Row:
        with storage._get_connection() as db:
            return _match(db, run_id, op, caps, digest)

    original = await asyncio.to_thread(inspect)
    if await connector.authorize(op, payload, write=False) is not True:
        raise PermissionError("Connector lookup denied")
    if caps != connector.capabilities:
        raise ActionBlocked("connector_changed")
    proof = original["receipt_digest"]
    if not proof:
        if not caps.lookup or not original["lookup"]:
            return "unknown"
        observation = await connector.lookup(op, digest)
        _validate_observation(connector, caps, observation, op, digest)
        if observation.outcome == "applied":
            proof = _proof(observation)
        elif observation.outcome != "absent" or not retry:
            return observation.outcome

    owner = json.dumps(local_process_owner())

    def reserve() -> None:
        with storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _match(db, run_id, op, caps, digest)
            now = time.time()
            window = min(caps.retry_seconds, row["retry_seconds"])
            if row["retried_at"] is not None or not 0 <= now - row["started"] < window:
                raise ActionBlocked("connector_retry_unavailable")
            db.execute(
                "UPDATE action_connectors SET retried_at=?,retry_owner=? "
                "WHERE operation_id=?",
                (now, owner, op),
            )
            append_event(
                db,
                run_id,
                "action.retry_dispatching",
                row["status"],
                datetime.now(timezone.utc).isoformat(),
            )
            db.commit()

    def settle(replayed: bool) -> None:
        with storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if replayed:
                if not db.execute(
                    "UPDATE action_connectors SET retry_owner=NULL WHERE "
                    "operation_id=? AND retry_owner=?",
                    (op, owner),
                ).rowcount:
                    raise ActionBlocked("lost_connector_owner")
            if proof:
                _match(db, run_id, op, caps, digest)
                db.execute(
                    "UPDATE action_connectors SET receipt_digest=? "
                    "WHERE operation_id=?",
                    (proof, op),
                )
                resolve_action(db, run_id, op, "applied", f"receipt:{proof}")
            db.commit()

    if proof:
        await asyncio.to_thread(settle, False)
        return "applied"
    if await connector.authorize(op, payload, write=True) is not True:
        raise PermissionError("Connector replay denied")
    if caps != connector.capabilities:
        raise ActionBlocked("connector_changed")
    reservation = asyncio.create_task(asyncio.to_thread(reserve))
    try:
        await asyncio.shield(reservation)
    except asyncio.CancelledError:
        await reservation
        await asyncio.to_thread(settle, True)
        raise
    try:
        if caps != connector.capabilities:
            raise ActionBlocked("connector_changed")
        if (
            not 0
            <= time.time() - original["started"]
            < min(caps.retry_seconds, original["retry_seconds"])
        ):
            raise ActionBlocked("connector_retry_unavailable")
        receipt = await connector.send(op, payload)
        _validate_observation(connector, caps, receipt, op, digest)
        if receipt.outcome == "applied":
            proof = _proof(receipt)
            return "applied"
        return "unknown"
    finally:
        await asyncio.to_thread(settle, True)
