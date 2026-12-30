"""Private scheduled result envelopes, independently leased from model execution."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from penguin.gateway.channels import (
    DeliveryConfig,
    GatewayError,
    ScheduledResult,
    WebhookAdapter,
)
from penguin.gateway.run_journal import utc_time
from penguin.runtime.persistence import append_event

if TYPE_CHECKING:
    import sqlite3

    from penguin.gateway.channels import OutboundMessage
    from penguin.gateway.jobs import Claim

__all__ = [
    "DeliveryTicket",
    "before_send",
    "claim_queued",
    "enqueue",
    "ensure_outbox",
    "finish_send",
    "recover_delivery",
]


@dataclass(frozen=True)
class DeliveryTicket:
    """One local send reservation. Only its owner may cross the send boundary."""

    run_id: str
    job_id: str
    session_id: str
    agent_id: str
    timeout_seconds: int
    token: str


def ensure_outbox(db: sqlite3.Connection) -> None:
    """Keep undelivered model output separate from the public history."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS gateway_outbox (
            run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, token TEXT,
            state TEXT NOT NULL CHECK(state IN ('queued','sending')),
            destination TEXT NOT NULL, message TEXT NOT NULL, digest TEXT NOT NULL,
            timeout_seconds INTEGER NOT NULL
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_due ON gateway_outbox(scope,state,token)"
    )


def _digest(destination: DeliveryConfig, payload: str) -> str:
    """Pin the destination, including a webhook's resolved URL, without storing it."""
    binding = destination.model_dump_json()
    if destination.channel == "webhook":
        binding += "\0" + WebhookAdapter.destination(destination.target or "")
    return hashlib.sha256(f"{binding}\0{payload}".encode()).hexdigest()


def enqueue(
    db: sqlite3.Connection, scope: str, claim: Claim, result: OutboundMessage
) -> DeliveryTicket:
    """Persist the exact result under the transaction that completes execution."""
    job = claim.job
    if (
        result.session_id != claim.session_id
        or result.agent_id != job.agent_id
        or (isinstance(result, ScheduledResult) and result.run_id != claim.run_id)
    ):
        raise ValueError("The result does not belong to this scheduled Run")
    message = ScheduledResult(
        session_id=claim.session_id,
        run_id=claim.run_id,
        job_id=job.id,
        agent_id=job.agent_id,
        text=result.text,
    )
    payload = message.model_dump_json()
    try:
        digest = _digest(job.delivery, payload)
    except GatewayError:
        # A removed destination invalidates delivery, not the completed Run.
        digest = ""
    token = uuid4().hex
    db.execute(
        """INSERT INTO gateway_outbox(run_id,scope,token,state,destination,
               message,digest,timeout_seconds) VALUES (?,?,?,'queued',?,?,?,?)""",
        (
            claim.run_id,
            scope,
            token,
            job.delivery.model_dump_json(),
            payload,
            digest,
            job.timeout_seconds,
        ),
    )
    return DeliveryTicket(
        claim.run_id, job.id, claim.session_id, job.agent_id, job.timeout_seconds, token
    )


def recover_delivery(db: sqlite3.Connection, scope: str, run_id: str) -> bool:
    """Re-lease only envelopes that have never crossed the send boundary."""
    if db.execute(
        "UPDATE gateway_outbox SET token=NULL WHERE scope=? AND run_id=? "
        "AND state='queued'",
        (scope, run_id),
    ).rowcount:
        return True
    db.execute(
        "DELETE FROM gateway_outbox WHERE scope=? AND run_id=? AND state='sending'",
        (scope, run_id),
    )
    return False


def claim_queued(
    db: sqlite3.Connection, scope: str, limit: int
) -> list[DeliveryTicket]:
    """Claim abandoned unsent work before polling for new model turns."""
    if (
        limit <= 0
        or not db.execute(
            "SELECT 1 FROM gateway_outbox WHERE scope=? AND state='queued' "
            "AND token IS NULL LIMIT 1",
            (scope,),
        ).fetchone()
    ):
        return []
    db.execute("BEGIN IMMEDIATE")
    rows = db.execute(
        """SELECT o.run_id,g.job_id,g.session_id,r.agent_id,o.timeout_seconds
           FROM gateway_outbox o JOIN gateway_runs g ON g.run_id=o.run_id
           JOIN runtime_jobs r ON r.job_id=o.run_id AND r.session_id=g.session_id
           WHERE g.scope=o.scope AND o.scope=? AND g.finished IS NULL
             AND g.delivery_status='pending' AND r.kind='scheduled_job'
             AND r.status IN ('completed','pending_review')
             AND o.state='queued' AND o.token IS NULL
           ORDER BY g.started,g.rowid LIMIT ?""",
        (scope, limit),
    ).fetchall()
    tickets = [DeliveryTicket(**dict(row), token=uuid4().hex) for row in rows]
    db.executemany(
        "UPDATE gateway_outbox SET token=? WHERE run_id=?",
        [(ticket.token, ticket.run_id) for ticket in tickets],
    )
    return tickets


def before_send(
    db: sqlite3.Connection, scope: str, ticket: DeliveryTicket, now: float
) -> tuple[ScheduledResult, DeliveryConfig] | None:
    """Check payload identity and persist sending before contacting a recipient."""
    row = db.execute(
        """SELECT o.*,r.status FROM gateway_outbox o
           JOIN gateway_runs g ON g.run_id=o.run_id AND g.scope=o.scope
           JOIN runtime_jobs r ON r.job_id=g.run_id AND r.session_id=g.session_id
           WHERE o.scope=? AND o.run_id=? AND o.token=? AND o.state='queued'
             AND g.job_id=? AND g.session_id=? AND g.finished IS NULL
             AND g.delivery_status='pending' AND r.agent_id=?
             AND r.kind='scheduled_job'
             AND r.status IN ('completed','pending_review')""",
        (
            scope,
            ticket.run_id,
            ticket.token,
            ticket.job_id,
            ticket.session_id,
            ticket.agent_id,
        ),
    ).fetchone()
    if not row:
        return None
    try:
        destination = DeliveryConfig.model_validate_json(row["destination"])
        message = ScheduledResult.model_validate_json(row["message"])
        if (
            message.session_id != ticket.session_id
            or message.job_id != ticket.job_id
            or message.run_id != ticket.run_id
            or message.agent_id != ticket.agent_id
            or message.target is not None
            or _digest(destination, row["message"]) != row["digest"]
        ):
            raise ValueError("Destination or message changed")
    except (ValueError, GatewayError) as exc:
        raise GatewayError(
            "Cannot verify queued delivery", code="DELIVERY_CHANGED"
        ) from exc
    db.execute(
        "UPDATE gateway_outbox SET state='sending' WHERE run_id=?", (ticket.run_id,)
    )
    append_event(
        db,
        ticket.run_id,
        "delivery.dispatching",
        row["status"],
        utc_time(now).isoformat(),
    )
    return message, destination


def finish_send(
    db: sqlite3.Connection, scope: str, ticket: DeliveryTicket, outcome: str
) -> bool:
    """Release a queued send or consume its payload in the receipt transaction."""
    if outcome == "lost_delivery":
        return False
    row = db.execute(
        "SELECT state FROM gateway_outbox WHERE scope=? AND run_id=? AND token=?",
        (scope, ticket.run_id, ticket.token),
    ).fetchone()
    if not row:
        return False
    if row["state"] == "queued" and outcome != "delivery_failed":
        db.execute(
            "UPDATE gateway_outbox SET token=NULL WHERE run_id=?", (ticket.run_id,)
        )
        return False
    db.execute("DELETE FROM gateway_outbox WHERE run_id=?", (ticket.run_id,))
    return True
