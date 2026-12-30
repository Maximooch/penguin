"""Durable storage for public runtime event envelopes.

The ledger stores redacted public ``RuntimeEvent`` records for replay and
runtime observability. It is intentionally not the conversation transcript or a
private diagnostics store.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from penguin.config import WORKSPACE_PATH
from penguin.system.runtime_event_projection import (
    directory_key,
    ledger_identifier,
    project_runtime_event,
)
from penguin.system.runtime_events import (
    RUNTIME_EVENT_SCHEMA_VERSION,
    redact_runtime_payload,
    set_runtime_event_sequence_floor,
)

DEFAULT_LEDGER_MAX_EVENTS = 100_000
DEFAULT_LEDGER_MAX_AGE_DAYS = 14
DEFAULT_LEDGER_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_LEDGER_CLEANUP_INTERVAL_SECONDS = 60.0
_RUNTIME_EVENT_LEDGER_ATTR = "_runtime_event_ledger_v1"
_PROJECTION_VERSION = 1
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeEventLedgerPolicy:
    """Retention and cleanup policy for the runtime event ledger.

    Attributes:
        max_events: Maximum retained event rows before oldest-row cleanup;
            ``None`` or 0 means no count limit, like the other limits.
        max_age_seconds: Optional event-age retention window in seconds.
        max_bytes: Optional soft on-disk size limit for the SQLite database and
            WAL sidecar.
        cleanup_interval_seconds: Minimum seconds between automatic cleanups.
    """

    max_events: int | None = DEFAULT_LEDGER_MAX_EVENTS
    max_age_seconds: int | None = DEFAULT_LEDGER_MAX_AGE_DAYS * 24 * 60 * 60
    max_bytes: int | None = DEFAULT_LEDGER_MAX_BYTES
    cleanup_interval_seconds: float = DEFAULT_LEDGER_CLEANUP_INTERVAL_SECONDS


@dataclass(frozen=True)
class ReplayResult:
    """Ledger replay lookup result.

    Attributes:
        found: Whether the replay cursor was present in retained ledger rows.
        events: RuntimeEvent envelopes retained after the replay cursor.
        oldest_event_id: Oldest currently retained RuntimeEvent id, if any.
        newest_event_id: Newest currently retained RuntimeEvent id, if any.
    """

    found: bool
    events: list[dict[str, Any]]
    oldest_event_id: str | None = None
    newest_event_id: str | None = None


def default_ledger_path() -> Path:
    """Return the default on-disk SQLite path for runtime events.

    Returns:
        Configured ledger path from ``PENGUIN_RUNTIME_EVENT_LEDGER_PATH`` or
        the default path under ``WORKSPACE_PATH/runtime_events``.
    """
    override = os.getenv("PENGUIN_RUNTIME_EVENT_LEDGER_PATH")
    if override:
        return Path(override).expanduser()
    return Path(WORKSPACE_PATH).expanduser() / "runtime_events" / "runtime_events.db"


def policy_from_env() -> RuntimeEventLedgerPolicy:
    """Build a ledger policy from environment variables.

    Returns:
        RuntimeEventLedgerPolicy populated from ``PENGUIN_RUNTIME_EVENT_*``
        settings, with defaults for missing or malformed values.
    """
    return RuntimeEventLedgerPolicy(
        max_events=_env_optional_int(
            "PENGUIN_RUNTIME_EVENT_LEDGER_MAX_EVENTS",
            DEFAULT_LEDGER_MAX_EVENTS,
        ),
        max_age_seconds=_env_age_seconds(
            "PENGUIN_RUNTIME_EVENT_LEDGER_MAX_AGE_DAYS",
            DEFAULT_LEDGER_MAX_AGE_DAYS,
        ),
        max_bytes=_env_optional_int(
            "PENGUIN_RUNTIME_EVENT_LEDGER_MAX_BYTES",
            DEFAULT_LEDGER_MAX_BYTES,
        ),
        cleanup_interval_seconds=_env_cleanup_interval_seconds(
            "PENGUIN_RUNTIME_EVENT_LEDGER_CLEANUP_INTERVAL_SECONDS",
            DEFAULT_LEDGER_CLEANUP_INTERVAL_SECONDS,
        ),
    )


def get_runtime_event_ledger(core: Any | None = None) -> RuntimeEventLedger:
    """Return the shared runtime event ledger.

    Args:
        core: Optional Penguin core object that should own an isolated ledger
            instance for this process.

    Returns:
        RuntimeEventLedger attached to ``core`` when provided, otherwise the
        process-level ledger.
    """
    if core is not None:
        existing = getattr(core, _RUNTIME_EVENT_LEDGER_ATTR, None)
        if isinstance(existing, RuntimeEventLedger):
            return existing
        ledger = _open_ledger()
        setattr(core, _RUNTIME_EVENT_LEDGER_ATTR, ledger)
        return ledger

    global _PROCESS_LEDGER
    if _PROCESS_LEDGER is None:
        _PROCESS_LEDGER = _open_ledger()
    return _PROCESS_LEDGER


def _open_ledger() -> RuntimeEventLedger:
    """Open the ledger and continue each stream's sequence after what it holds."""
    ledger = RuntimeEventLedger(default_ledger_path(), policy=policy_from_env())
    set_runtime_event_sequence_floor(ledger.last_sequence)
    return ledger


class RuntimeEventLedger:
    """SQLite-backed append-only ledger for public runtime events.

    The ledger stores only already-redacted public RuntimeEvent envelopes. It
    provides durable replay and bounded retention for SSE/client reconnects; it
    is not the private transcript or diagnostics store.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        policy: RuntimeEventLedgerPolicy | None = None,
    ) -> None:
        self.path = Path(path).expanduser()
        self.policy = policy or RuntimeEventLedgerPolicy()
        self._lock = threading.RLock()
        self._local = threading.local()
        self._last_cleanup = 0.0
        self._initialized = False

    def append(self, event: Mapping[str, Any]) -> bool:
        """Persist a redacted public RuntimeEvent envelope.

        Args:
            event: Candidate RuntimeEvent envelope.

        Returns:
            True when a new row was inserted. False when the event is invalid,
            unsafe to persist, or already present.
        """
        if not self._validate_event(event):
            return False
        safe = project_runtime_event(event)

        with self._lock:
            conn = self._thread_connection()
            try:
                self._ensure_schema(conn)
                inserted = self._append_batch(conn, [safe]) > 0
                self.cleanup_if_due(conn=conn)
                conn.commit()
                return inserted
            except Exception:
                conn.rollback()
                raise

    def extend(self, events: Iterable[Mapping[str, Any]]) -> int:
        """Persist multiple redacted public RuntimeEvent envelopes.

        All accepted events are inserted in a single transaction with one
        commit, so a burst of streamed events never incurs per-event fsyncs.

        Args:
            events: Iterable of candidate RuntimeEvent envelopes.

        Returns:
            Number of rows inserted into the ledger. Invalid or duplicate
            events are skipped and do not count toward the total.
        """
        pending = [
            project_runtime_event(event)
            for event in events
            if self._validate_event(event)
        ]
        if not pending:
            return 0

        with self._lock:
            conn = self._thread_connection()
            try:
                self._ensure_schema(conn)
                accepted = self._append_batch(conn, pending)
                self.cleanup_if_due(conn=conn)
                conn.commit()
                return accepted
            except Exception:
                conn.rollback()
                raise

    def _append_batch(
        self, conn: sqlite3.Connection, pending: list[dict[str, Any]]
    ) -> int:
        """Allocate replay order under the SQLite writer lock, once per batch.

        A live event already has an opaque cursor. Keep it stable even if a
        racing process committed the same proposed sequence. Repeated delivery
        of that cursor must not advance the durable sequence.
        """
        conn.execute("BEGIN IMMEDIATE")
        floors: dict[str, int] = {}
        before = conn.total_changes
        for event in pending:
            stream = event["stream_id"]
            if stream not in floors:
                row = conn.execute(
                    "SELECT MAX(sequence) FROM runtime_events WHERE stream_id = ?",
                    (stream,),
                ).fetchone()
                floors[stream] = int(row[0] or 0)
            sequence = max(floors[stream] + 1, event["sequence"])
            if sequence >= 2**63:
                raise OverflowError("Runtime event stream sequence exhausted")
            event["sequence"] = sequence
            prior = conn.total_changes
            self._insert_event(conn, event)
            if conn.total_changes > prior:
                floors[stream] = sequence
        return conn.total_changes - before

    @staticmethod
    def _validate_event(event: Mapping[str, Any]) -> bool:
        """Return whether an event is safe and eligible for the ledger."""
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id:
            return False
        return _looks_like_public_runtime_event(event)

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection,
        event: Mapping[str, Any],
        *,
        rowid: int | None = None,
        inserted_at: int | None = None,
    ) -> None:
        """Write one projected row, retaining cursor order on schema upgrades."""
        event_id = event.get("id")
        scope = event.get("scope")
        if not isinstance(scope, Mapping):
            scope = {}
        privacy = event.get("privacy")
        if not isinstance(privacy, Mapping):
            privacy = {}
        payload = event.get("payload")
        projections = event.get("projections")
        conn.execute(
            """
            INSERT OR IGNORE INTO runtime_events (
                rowid,
                event_id,
                stream_id,
                sequence,
                event_type,
                category,
                event_time,
                inserted_at,
                session_id,
                conversation_id,
                agent_id,
                task_id,
                run_id,
                project_id,
                directory,
                privacy_classification,
                redacted,
                payload_json,
                projection_json,
                event_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rowid,
                event_id,
                _string_or_none(event.get("stream_id")) or "global",
                _positive_int_or_zero(event.get("sequence")),
                _string_or_none(event.get("type")) or "unknown",
                _string_or_none(event.get("category")) or "session_lifecycle",
                _positive_int_or_zero(event.get("time")),
                inserted_at if inserted_at is not None else int(time.time() * 1000),
                _string_or_none(scope.get("session_id")),
                _string_or_none(scope.get("conversation_id")),
                _string_or_none(scope.get("agent_id")),
                _string_or_none(scope.get("task_id")),
                _string_or_none(scope.get("run_id")),
                _string_or_none(scope.get("project_id")),
                _string_or_none(scope.get("directory_key")),
                _string_or_none(privacy.get("classification")) or "public",
                1 if privacy.get("redacted") else 0,
                _json_dump(payload if isinstance(payload, Mapping) else {}),
                _json_dump(projections if isinstance(projections, Mapping) else {}),
                _json_dump(dict(event)),
            ),
        )

    def contains(self, event_id: str) -> bool:
        """Return whether an event id exists in the ledger.

        Args:
            event_id: RuntimeEvent id to look up.

        Returns:
            True when the event id is currently retained.
        """
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                row = conn.execute(
                    "SELECT 1 FROM runtime_events WHERE event_id = ? LIMIT 1",
                    (ledger_identifier(event_id),),
                ).fetchone()
                return row is not None
            finally:
                conn.close()

    def last_sequence(self, stream_id: str) -> int:
        """Return the highest retained sequence for a stream, or 0.

        Args:
            stream_id: RuntimeEvent stream id.

        Returns:
            The largest stored ``sequence`` for the stream, or 0 when none.
        """
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                row = conn.execute(
                    "SELECT MAX(sequence) FROM runtime_events WHERE stream_id = ?",
                    (ledger_identifier(stream_id),),
                ).fetchone()
                return int(row[0] or 0) if row is not None else 0
            finally:
                conn.close()

    def replay_after(
        self,
        last_event_id: str,
        *,
        limit: int | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        directory: str | None = None,
    ) -> ReplayResult:
        """Return events after ``last_event_id`` in durable insertion order.

        Args:
            last_event_id: RuntimeEvent id supplied by a reconnecting client.
            limit: Optional maximum number of events to return.
            session_id: Optional session scope for replay filtering.
            agent_id: Optional agent scope for replay filtering.
            directory: Optional directory scope for replay filtering.

        Returns:
            ReplayResult with retained events after the cursor, or a gap result
            when the cursor is no longer retained.
        """
        if not isinstance(last_event_id, str) or not last_event_id:
            return ReplayResult(found=False, events=[], **self.bounds())

        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                cursor_row = conn.execute(
                    "SELECT rowid FROM runtime_events WHERE event_id = ? LIMIT 1",
                    (ledger_identifier(last_event_id),),
                ).fetchone()
                bounds = self.bounds(conn=conn)
                if cursor_row is None:
                    return ReplayResult(found=False, events=[], **bounds)

                clauses = ["rowid > ?"]
                params: list[Any] = [cursor_row["rowid"]]
                if session_id:
                    clauses.append("(session_id = ? OR session_id IS NULL)")
                    params.append(ledger_identifier(session_id))
                if agent_id:
                    clauses.append("(agent_id = ? OR agent_id IS NULL)")
                    params.append(ledger_identifier(agent_id))
                if directory:
                    clauses.append("(directory = ? OR directory IS NULL)")
                    params.append(directory_key(directory))

                sql = """
                    SELECT event_json
                    FROM runtime_events
                    WHERE {where_clause}
                    ORDER BY rowid ASC
                """.format(where_clause=" AND ".join(clauses))
                if limit is not None and limit > 0:
                    sql += " LIMIT ?"
                    params.append(limit)
                rows = conn.execute(sql, params).fetchall()
                return ReplayResult(
                    found=True,
                    events=[_json_load(row["event_json"]) for row in rows],
                    **bounds,
                )
            finally:
                conn.close()

    def newest(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return newest retained events in insertion order.

        Args:
            limit: Maximum number of events to return.

        Returns:
            Retained RuntimeEvent envelopes ordered oldest-to-newest within the
            selected newest slice.
        """
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                rows = conn.execute(
                    """
                    SELECT event_json
                    FROM runtime_events
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (max(limit, 0),),
                ).fetchall()
                return [_json_load(row["event_json"]) for row in reversed(rows)]
            finally:
                conn.close()

    def bounds(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, str | None]:
        """Return oldest and newest retained event ids.

        Args:
            conn: Optional existing SQLite connection to reuse.

        Returns:
            Mapping with ``oldest_event_id`` and ``newest_event_id`` values.
        """
        owns_connection = conn is None
        if conn is None:
            conn = self._connect()
        try:
            self._ensure_schema(conn)
            oldest = conn.execute(
                "SELECT event_id FROM runtime_events ORDER BY rowid ASC LIMIT 1"
            ).fetchone()
            newest = conn.execute(
                "SELECT event_id FROM runtime_events ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return {
                "oldest_event_id": oldest["event_id"] if oldest else None,
                "newest_event_id": newest["event_id"] if newest else None,
            }
        finally:
            if owns_connection:
                conn.close()

    def cleanup_if_due(self, *, conn: sqlite3.Connection | None = None) -> None:
        """Run throttled retention cleanup when the policy interval has elapsed.

        Args:
            conn: Optional existing SQLite connection to reuse.
        """
        now = time.monotonic()
        if (
            self.policy.cleanup_interval_seconds > 0
            and now - self._last_cleanup < self.policy.cleanup_interval_seconds
        ):
            return
        self.cleanup(conn=conn)
        self._last_cleanup = now

    def cleanup(self, *, conn: sqlite3.Connection | None = None) -> None:
        """Apply max-events, max-age, and soft max-size retention rules.

        Args:
            conn: Optional existing SQLite connection to reuse.
        """
        owns_connection = conn is None
        if conn is None:
            conn = self._connect()
        try:
            self._ensure_schema(conn)
            self._cleanup_by_age(conn)
            self._cleanup_by_count(conn)
            self._cleanup_by_size(conn)
            conn.commit()
        finally:
            if owns_connection:
                conn.close()

    def _cleanup_by_age(self, conn: sqlite3.Connection) -> None:
        if self.policy.max_age_seconds is None or self.policy.max_age_seconds <= 0:
            return
        cutoff_ms = int((time.time() - self.policy.max_age_seconds) * 1000)
        conn.execute("DELETE FROM runtime_events WHERE event_time < ?", (cutoff_ms,))

    def _cleanup_by_count(self, conn: sqlite3.Connection) -> None:
        if self.policy.max_events is None or self.policy.max_events <= 0:
            return
        count = conn.execute("SELECT COUNT(*) AS count FROM runtime_events").fetchone()[
            "count"
        ]
        overflow = int(count) - self.policy.max_events
        if overflow <= 0:
            return
        conn.execute(
            """
            DELETE FROM runtime_events
            WHERE rowid IN (
                SELECT rowid FROM runtime_events ORDER BY rowid ASC LIMIT ?
            )
            """,
            (overflow,),
        )

    def _cleanup_by_size(self, conn: sqlite3.Connection) -> None:
        max_bytes = self.policy.max_bytes
        if max_bytes is None or max_bytes <= 0:
            return

        # WAL bytes are included in the soft cap. Checkpoint first so a large
        # sidecar does not make the row-pruning estimate over-delete retained
        # replay history when truncating the WAL would be enough.
        conn.commit()
        if not self._checkpoint_wal(conn):
            return
        # Reclaim free pages first, so only retained events count against
        # the cap and rows are never deleted to pay for empty pages.
        self._incremental_vacuum(conn)
        conn.commit()
        self._checkpoint_wal(conn)
        current_size = self._database_size_bytes(conn)
        if current_size <= max_bytes:
            return

        count = conn.execute("SELECT COUNT(*) AS count FROM runtime_events").fetchone()[
            "count"
        ]
        retained_count = int(count)
        if retained_count <= 1:
            self._incremental_vacuum(conn)
            return

        low_water = max(1, int(max_bytes * 0.9))
        estimated_bytes_per_row = max(1, current_size // retained_count)
        target_count = max(1, low_water // estimated_bytes_per_row)
        if target_count >= retained_count:
            target_count = retained_count - 1
        delete_count = max(1, retained_count - target_count)
        delete_count = min(delete_count, retained_count - 1)
        conn.execute(
            """
            DELETE FROM runtime_events
            WHERE rowid IN (
                SELECT rowid FROM runtime_events ORDER BY rowid ASC LIMIT ?
            )
            """,
            (delete_count,),
        )
        conn.commit()
        if not self._checkpoint_wal(conn):
            return
        self._incremental_vacuum(conn)
        conn.commit()
        self._checkpoint_wal(conn)

    def _checkpoint_wal(self, conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.DatabaseError:
            return False
        if row is None:
            return False
        return int(row[0]) == 0

    def _incremental_vacuum(self, conn: sqlite3.Connection) -> None:
        try:
            # The pragma frees one page per step. execute() steps it once on
            # Python 3.11 (one page freed); executescript() runs it to
            # completion on every supported version.
            conn.executescript("PRAGMA incremental_vacuum;")
        except sqlite3.DatabaseError:
            pass

    def _database_size_bytes(self, conn: sqlite3.Connection) -> int:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        logical_size = int(page_count) * int(page_size)
        file_size = self.path.stat().st_size if self.path.exists() else 0
        wal_size = _path_size(self.path.with_name(f"{self.path.name}-wal"))
        return max(logical_size, file_size) + wal_size

    def _thread_connection(self) -> sqlite3.Connection:
        conn = getattr(self._local, "connection", None)
        if isinstance(conn, sqlite3.Connection):
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                pass
        conn = self._connect()
        self._local.connection = conn
        return conn

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        auto_vacuum = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        if int(auto_vacuum) != 2:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("VACUUM")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runtime_events (
                event_id TEXT PRIMARY KEY,
                stream_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                category TEXT NOT NULL,
                event_time INTEGER NOT NULL,
                inserted_at INTEGER NOT NULL,
                session_id TEXT,
                conversation_id TEXT,
                agent_id TEXT,
                task_id TEXT,
                run_id TEXT,
                project_id TEXT,
                directory TEXT,
                privacy_classification TEXT,
                redacted INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL,
                projection_json TEXT NOT NULL,
                event_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_runtime_events_stream_sequence
            ON runtime_events(stream_id, sequence)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_runtime_events_scope
            ON runtime_events(session_id, agent_id, directory)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_runtime_events_time
            ON runtime_events(event_time)
            """
        )
        conn.commit()
        self._upgrade_projection(conn)
        self._initialized = True

    def _upgrade_projection(self, conn: sqlite3.Connection) -> None:
        """Rewrite pre-projection rows once, before any historic replay.

        Keep SQLite rowids so a reconnect cursor retains its position. The
        write lock also keeps two starting processes from racing the migration.
        A malformed legacy row is represented by a gap, never its raw contents.
        """
        if conn.execute("PRAGMA user_version").fetchone()[0] >= _PROJECTION_VERSION:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] >= _PROJECTION_VERSION:
                return
            conn.execute("PRAGMA secure_delete=ON")
            cursor = 0
            while rows := conn.execute(
                "SELECT rowid, event_id, event_json, inserted_at, event_time, "
                "session_id, agent_id, directory, stream_id, sequence "
                "FROM runtime_events WHERE rowid > ? ORDER BY rowid LIMIT 64",
                (cursor,),
            ).fetchall():
                for row in rows:
                    cursor = row["rowid"]
                    try:
                        original = _json_load(row["event_json"])
                    except (ValueError, TypeError, RecursionError):
                        logger.warning(
                            "Invalid runtime ledger record at row %s", cursor
                        )
                        original = {}
                    if not isinstance(original.get("payload"), Mapping):
                        original = {
                            "type": "runtime.unknown",
                            "stream_id": row["stream_id"],
                            "sequence": row["sequence"],
                            "time": row["event_time"],
                            "scope": {
                                key: row[key]
                                for key in ("session_id", "agent_id", "directory")
                            },
                            "payload": {"unavailable": True},
                        }
                    original["id"] = row["event_id"]
                    projected = project_runtime_event(original)
                    conn.execute(
                        "DELETE FROM runtime_events WHERE rowid = ?", (cursor,)
                    )
                    changes = conn.total_changes
                    self._insert_event(
                        conn, projected, rowid=cursor, inserted_at=row["inserted_at"]
                    )
                    if changes == conn.total_changes:
                        raise sqlite3.IntegrityError(
                            "Conflicting runtime event identity"
                        )
            conn.execute(f"PRAGMA user_version={_PROJECTION_VERSION}")
        self._checkpoint_wal(conn)


_PROCESS_LEDGER: RuntimeEventLedger | None = None


def _looks_like_public_runtime_event(event: Mapping[str, Any]) -> bool:
    schema = event.get("schema_version")
    if schema != RUNTIME_EVENT_SCHEMA_VERSION:
        return False
    event_type = event.get("type")
    event_id = event.get("id")
    payload = event.get("payload")
    privacy = event.get("privacy")
    if not (
        isinstance(event_type, str)
        and bool(event_type)
        and isinstance(event_id, str)
        and bool(event_id)
        and isinstance(payload, Mapping)
        and isinstance(privacy, Mapping)
    ):
        return False

    classification = privacy.get("classification")
    redacted = privacy.get("redacted")
    redacted_fields = privacy.get("redacted_fields")
    event_is_safely_redacted = _value_is_already_redacted(event)
    if classification == "public" and redacted is False:
        return event_is_safely_redacted
    if (
        classification == "sensitive"
        and redacted is True
        and isinstance(redacted_fields, list)
    ):
        return event_is_safely_redacted
    return False


def _value_is_already_redacted(value: Mapping[str, Any]) -> bool:
    redacted_value, _redacted_fields = redact_runtime_payload(dict(value))
    return _json_dump(redacted_value) == _json_dump(value)


def _path_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _json_dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _json_load(value: str) -> dict[str, Any]:
    loaded = json.loads(value)
    return loaded if isinstance(loaded, dict) else {}


def _string_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _positive_int_or_zero(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def _env_optional_int(name: str, default: int | None) -> int | None:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    if raw.lower() in {"none", "off", "disabled", "0"}:
        return None
    try:
        return int(raw)
    except ValueError:
        return default


def _env_cleanup_interval_seconds(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    if raw.lower() in {"none", "off", "disabled", "0"}:
        return math.inf
    try:
        parsed = float(raw)
    except ValueError:
        return default
    return parsed if parsed > 0 else math.inf


def _env_age_seconds(name: str, default_days: int) -> int | None:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default_days * 24 * 60 * 60
    if raw.lower() in {"none", "off", "disabled", "0"}:
        return None
    try:
        return int(raw) * 24 * 60 * 60
    except ValueError:
        return default_days * 24 * 60 * 60


__all__ = [
    "DEFAULT_LEDGER_CLEANUP_INTERVAL_SECONDS",
    "DEFAULT_LEDGER_MAX_AGE_DAYS",
    "DEFAULT_LEDGER_MAX_BYTES",
    "DEFAULT_LEDGER_MAX_EVENTS",
    "ReplayResult",
    "RuntimeEventLedger",
    "RuntimeEventLedgerPolicy",
    "default_ledger_path",
    "get_runtime_event_ledger",
    "policy_from_env",
]
