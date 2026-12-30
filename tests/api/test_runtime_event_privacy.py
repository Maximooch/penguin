"""Disk, migration and live-vs-replay contracts for runtime event privacy."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest

from penguin.system.runtime_event_ledger import RuntimeEventLedger
from penguin.system.runtime_events import build_runtime_event
from penguin.web.sse_events import events_sse, flush_runtime_event_ledger
from tests.api.test_sse_and_status_scoping import _parse_sse
from tests.api.test_sse_lag_recovery import _core, _message

if TYPE_CHECKING:
    from pathlib import Path


def _private_event(directory: str, index: int) -> dict:
    return build_runtime_event(
        event_type="message.part.updated",
        payload={
            "sessionID": "session_one",
            "agentID": "worker",
            "directory": directory,
            "part": {
                "type": "tool",
                "callID": "call_123",
                "tool": "read_file",
                "text": "private text",
                "state": {
                    "status": "completed",
                    "time": {"start": 10, "end": 11},
                    "input": {"command": "private command"},
                    "output": "private output",
                    "metadata": {"model": "test/model", "notes": "private notes"},
                },
            },
            "delta": "private delta",
            "tokens": {
                "input": 123,
                "output": 17,
                "cache": {"read": 15, "write": 7, "debug": "private cache"},
            },
            "future_extension": {"text": "private extension"},
        },
        correlation={"request_id": "req_123", "trace_id": "Bearer private trace"},
        actor={"id": "private actor"},
        scope={"workspace": "private workspace", "model_id": "sk-proj-private-value"},
        subject="private subject",
        projections={"opencode": {"id": "private projection"}},
        source="private source",
        sequence=index,
    )


@pytest.mark.parametrize("batch", [False, True])
def test_storage_allowlist_applies_to_every_column(tmp_path: Path, batch: bool) -> None:
    path = tmp_path / "ledger.db"
    root = str(tmp_path / "sensitive-project-name")
    event = _private_event(root, 1)
    event["extension"] = "private top-level data"
    event["privacy"]["redacted_fields"] = ["private field name"]
    ledger = RuntimeEventLedger(path)
    if batch:
        assert ledger.extend([event, event]) == 1
    else:
        assert ledger.append(event)
    with closing(sqlite3.connect(path)) as connection:
        row = connection.execute("SELECT * FROM runtime_events").fetchone()
    for needle in (
        "private text",
        "private command",
        "private output",
        "private notes",
        "private delta",
        "private cache",
        "private extension",
        "private actor",
        "private projection",
        "private subject",
        "private source",
        "private trace",
        "private workspace",
        "private top-level",
        "private field",
        "sensitive-project-name",
        "sk-proj-private-value",
    ):
        assert needle not in repr(row)
    stored = ledger.newest()[0]
    assert stored["privacy"]["requires_resync"]
    assert stored["payload"]["tokens"] == {
        "input": 123,
        "output": 17,
        "cache": {"read": 15, "write": 7},
    }
    assert stored["payload"]["part"] == {
        "type": "tool",
        "callID": "call_123",
        "tool": "read_file",
        "state": {
            "status": "completed",
            "time": {"start": 10, "end": 11},
            "metadata": {"model": "test/model"},
        },
    }
    assert stored["correlation"]["request_id"] == "req_123"
    assert event["payload"]["part"]["text"] == "private text"
    assert event["payload"]["delta"] == "private delta"


def test_legacy_rows_are_scrubbed_once_without_losing_cursor_order(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ledger.db"
    directory = str(tmp_path / "legacy-project")
    before = RuntimeEventLedger(path)
    events = [_private_event(directory, index) for index in range(1, 68)]
    assert before.extend(events) == len(events)
    with closing(sqlite3.connect(path)) as conn, conn:
        # Recreate the legacy, whole-envelope representation.
        conn.execute("PRAGMA user_version=0")
        conn.executemany(
            "UPDATE runtime_events SET event_json=?, payload_json=?, "
            "projection_json=?, directory=? WHERE event_id=?",
            [
                (
                    json.dumps(event),
                    json.dumps(event["payload"]),
                    json.dumps(event["projections"]),
                    directory,
                    event["id"],
                )
                for event in events
            ],
        )
        conn.execute("UPDATE runtime_events SET event_json='{' WHERE rowid=12")

    for _ in range(2):
        ledger = RuntimeEventLedger(path)
        replay = ledger.replay_after(events[0]["id"], directory=directory)
        assert [event["id"] for event in replay.events] == [
            event["id"] for event in events[1:]
        ]
        assert all(event["privacy"]["requires_resync"] for event in replay.events)
        assert not ledger.replay_after(events[0]["id"], directory=str(tmp_path)).events
        with closing(sqlite3.connect(path)) as conn:
            for row in conn.execute("SELECT * FROM runtime_events"):
                assert "private delta" not in repr(row)
                assert "private projection" not in repr(row)
                assert "legacy-project" not in repr(row)


def test_masked_identifiers_keep_cursor_and_filter_semantics(tmp_path: Path) -> None:
    ledger = RuntimeEventLedger(tmp_path / "ledger.db")
    events = [
        build_runtime_event(
            event_type="provider.retry",
            event_id=f"sk-proj-event-{index}",
            stream_id="token_private-stream",
            scope={"session_id": "secret_session", "agent_id": "password_private"},
            sequence=index,
            payload={
                "category": "rate_limit",
                "attempt_group_id": "group_1",
                "diagnostic_id": "diag_1",
                "retry_after_seconds": 0.5,
                "attempt": index,
                "max_attempts": 3,
                "recoverable": True,
            },
        )
        for index in (1, 2)
    ]
    assert ledger.extend(events) == 2
    assert ledger.contains(events[0]["id"])
    assert ledger.last_sequence(events[0]["stream_id"]) == 2
    replay = ledger.replay_after(events[0]["id"], **events[0]["scope"])
    assert replay.found
    assert len(replay.events) == 1
    assert replay.events[0]["payload"] == events[1]["payload"]
    assert not replay.events[0]["privacy"]["requires_resync"]
    assert not ledger.replay_after(events[0]["id"], session_id="other").events
    assert ledger.contains(replay.events[0]["id"])
    for secret in ("sk-proj-event", "token_private", "secret_session", "password_"):
        assert secret not in repr(ledger.newest())


def test_projection_upgrade_rolls_back_if_a_row_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ledger.db"
    events = [_private_event(str(tmp_path), index) for index in (1, 2)]
    assert RuntimeEventLedger(path).extend(events) == 2
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA user_version=0")
        conn.execute(
            "UPDATE runtime_events SET event_json=? WHERE rowid=1",
            (json.dumps(events[0]),),
        )

    ledger = RuntimeEventLedger(path)
    original_insert = ledger._insert_event

    def fail_second(conn, event, **kwargs):
        if kwargs["rowid"] == 2:
            raise sqlite3.OperationalError("disk full")
        original_insert(conn, event, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_insert_event", fail_second)
        with pytest.raises(sqlite3.OperationalError, match="disk full"):
            ledger.newest()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM runtime_events").fetchone()[0] == 2
    assert "private delta" not in repr(ledger.newest())
    assert len(ledger.newest()) == 2


@pytest.mark.asyncio
async def test_live_text_is_intact_and_replay_requests_one_refresh(
    tmp_path: Path,
) -> None:
    core = _core(tmp_path)

    async def open_stream(cursor: str | None = None):
        response = await events_sse(
            session_id="session_one",
            conversation_id=None,
            agent_id=None,
            directory=str(tmp_path),
            last_event_id=cursor,
        )
        stream = response.body_iterator
        await asyncio.wait_for(stream.__anext__(), timeout=2)
        return stream

    stream = await open_stream()
    await core.event_bus.emit("opencode_event", _message(1))
    first = _parse_sse(await asyncio.wait_for(stream.__anext__(), timeout=2))
    for text in ("private prefix", "private suffix"):
        await core.event_bus.emit(
            "opencode_event",
            {
                "type": "message.part.updated",
                "properties": {"sessionID": "session_one", "delta": text},
            },
        )
        live = _parse_sse(await asyncio.wait_for(stream.__anext__(), timeout=2))
        assert live["properties"]["delta"] == text
    await stream.aclose()
    await core.event_bus.emit("opencode_event", _message(2))
    await flush_runtime_event_ledger(core)

    stream = await open_stream(first["id"])
    gap = _parse_sse(await asyncio.wait_for(stream.__anext__(), timeout=2))
    assert gap["type"] == "server.replay_gap"
    assert gap["properties"]["reason"] == "content_not_retained"
    assert gap["id"] == live["id"]
    assert "private" not in repr(gap)
    next_event = _parse_sse(await asyncio.wait_for(stream.__anext__(), timeout=2))
    assert next_event["properties"]["id"] == "msg_2"
    await stream.aclose()
