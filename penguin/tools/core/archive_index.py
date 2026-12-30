"""Optional contentless FTS5 trigram acceleration for literal archive queries.

Only unchanged files can be skipped. A match is always verified and projected
from the canonical JSON bytes by the same code used for a direct scan.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.tools.core.archive_cache import MAX_INDEX_BYTES, ArchiveCache
from penguin.tools.core.archive_query import dialog_text

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

__all__ = ["ArchivePlan", "build_index", "load_plan"]

logger = logging.getLogger(__name__)
_VERSION = 1
_MAX_MESSAGE_CHARS = 256 * 1024
_MAX_ROWS = 200_000
_UNAVAILABLE = (
    "Local archive indexing requires SQLite FTS5 trigram and in-memory snapshots."
)


def _supported() -> bool:
    return all(
        hasattr(sqlite3.Connection, method) for method in ("serialize", "deserialize")
    )


def _database() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA trusted_schema=OFF")
    return connection


@dataclass(frozen=True, slots=True)
class ArchivePlan:
    """An empty candidate set skips the source, None requires a direct scan."""

    digests: dict[str, bytes]
    hits: dict[str, set[int]]

    def candidates(self, source: str, raw: bytes | bytearray) -> set[int] | None:
        expected = self.digests.get(source)
        if expected is None or hashlib.sha256(raw).digest() != expected:
            return None
        return self.hits.get(source, set())


def load_plan(root: Path, needle: str) -> ArchivePlan | None:
    """Authenticate before deserializing. SQLite operators are always literal."""
    folded = needle.casefold()
    if not _supported() or len(folded) < 3 or "\x00" in folded:
        return None
    try:
        content = ArchiveCache.for_root(root).load()
        with closing(_database()) as db:
            db.deserialize(content)
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA user_version").fetchone()[0] != _VERSION:
                return None
            digests = dict(db.execute("SELECT path, digest FROM sources"))
            matches: dict[str, set[int]] = {}
            literal = '"' + folded.replace('"', '""') + '"'
            for path, offset in db.execute(
                "SELECT sources.path, messages.position FROM terms "
                "JOIN messages ON messages.id = terms.rowid "
                "JOIN sources ON sources.id = messages.source "
                "WHERE terms MATCH ?",
                (literal,),
            ):
                matches.setdefault(path, set()).add(offset)
            return ArchivePlan(digests, matches)
    except FileNotFoundError:
        return None
    except (ValueError, OSError, sqlite3.Error, OverflowError):
        logger.debug("Archive index unavailable, scanning saved conversations")
        return None


def _indexable(messages: list[Any]) -> list[tuple[int, str]] | None:
    """Decline a whole file if some of its searchable text cannot be indexed."""
    rows = []
    for position, message in enumerate(messages):
        text = dialog_text(message)
        if not text:
            continue
        if len(text) > _MAX_MESSAGE_CHARS or "\x00" in text:
            return None
        try:
            text.encode("utf-8")
        except UnicodeError:
            return None
        rows.append((position, text.casefold()))
    return rows


def build_index(
    root: Path, sources: Iterable[tuple[str, bytes, list[Any]]]
) -> dict[str, int]:
    """Rebuild in memory and publish only after every insertion succeeds."""
    if not _supported():
        raise RuntimeError(_UNAVAILABLE)
    sessions = messages = skipped = 0
    with closing(_database()) as db:
        try:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={MAX_INDEX_BYTES // page_size}")
            db.execute(f"PRAGMA user_version={_VERSION}")
            db.executescript(
                """
                CREATE TABLE sources (
                    id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    digest BLOB NOT NULL
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY,
                    source INTEGER NOT NULL REFERENCES sources,
                    position INTEGER NOT NULL
                );
                CREATE VIRTUAL TABLE terms USING fts5(
                    body, content='', tokenize='trigram case_sensitive 1'
                );
                """
            )
        except sqlite3.Error as error:
            raise RuntimeError(_UNAVAILABLE) from error
        for source, digest, records in sources:
            rows = _indexable(records)
            if rows is None or messages + len(rows) > _MAX_ROWS:
                skipped += 1
                continue
            owner = db.execute(
                "INSERT INTO sources(path, digest) VALUES(?, ?)", (source, digest)
            ).lastrowid
            for offset, folded in rows:
                row = db.execute(
                    "INSERT INTO messages(source, position) VALUES(?, ?)",
                    (owner, offset),
                ).lastrowid
                db.execute("INSERT INTO terms(rowid, body) VALUES(?, ?)", (row, folded))
            sessions += 1
            messages += len(rows)
        db.commit()
        snapshot = db.serialize()
    ArchiveCache.for_root(root).publish(snapshot)
    return {"sessions": sessions, "messages": messages, "skipped": skipped}
