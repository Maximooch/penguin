"""Atomic redemption for browser WebSocket tickets. No raw credentials on disk."""

from __future__ import annotations

import time

from penguin.web.services.web_admission import AdmissionUnavailable, admission_write

__all__ = ["issue_ticket", "take_ticket"]

_CAPACITY = 4096
_PER_OWNER = 64


def issue_ticket(digest: str, owner: str, expires: int, grant: str) -> None:
    """Commit a bounded receipt before returning a ticket to a caller."""
    with admission_write() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS websocket_tickets (
            digest TEXT PRIMARY KEY, owner TEXT NOT NULL, expires INTEGER NOT NULL,
            grant TEXT NOT NULL
        )""")
        db.execute(
            "DELETE FROM websocket_tickets WHERE expires <= ?", (int(time.time()),)
        )
        total, pending = db.execute(
            "SELECT count(*), count(*) FILTER (WHERE owner = ?) FROM websocket_tickets",
            (owner,),
        ).fetchone()
        if total >= _CAPACITY or pending >= _PER_OWNER:
            raise AdmissionUnavailable("WebSocket ticket capacity reached")
        db.execute(
            "INSERT INTO websocket_tickets VALUES (?, ?, ?, ?)",
            (digest, owner, expires, grant),
        )


def take_ticket(digest: str) -> str | None:
    """Consume once, including when subsequent checks reject the handshake."""
    with admission_write() as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='websocket_tickets'"
        ).fetchone():
            return None
        row = db.execute(
            "SELECT grant FROM websocket_tickets WHERE digest = ?", (digest,)
        ).fetchone()
        if not row:
            return None
        db.execute("DELETE FROM websocket_tickets WHERE digest = ?", (digest,))
        return row[0]
