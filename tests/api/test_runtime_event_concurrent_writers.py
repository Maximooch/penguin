"""Bounded live sequence state and authoritative SQLite batch ordering."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from penguin.system import runtime_events
from penguin.system.runtime_event_ledger import RuntimeEventLedger


@pytest.fixture(autouse=True)
def reset_sequences():
    runtime_events.reset_runtime_event_sequences()
    yield
    runtime_events.reset_runtime_event_sequences()


def _event(stream):
    return runtime_events.build_runtime_event(
        event_type="session.status", payload={}, stream_id=stream
    )


def test_eviction_before_flush_keeps_local_progress(monkeypatch):
    monkeypatch.setattr(runtime_events, "_MAX_ACTIVE_STREAMS", 2)
    runtime_events.set_runtime_event_sequence_floor(lambda _: 0)
    first = _event("a")
    second = _event("a")
    _event("b")
    _event("c")
    resumed = _event("a")
    assert len(runtime_events._SEQUENCE_COUNTERS) == 2
    assert first["sequence"] < second["sequence"] < resumed["sequence"]
    assert len({first["id"], second["id"], resumed["id"]}) == 3


def test_independent_processes_use_unique_cursors_before_flush(tmp_path):
    path = tmp_path / "ledger.db"
    # Each process builds before either batch is persisted. Both see floor zero.
    script = """
import json
import sys
from penguin.system import runtime_events
from penguin.system.runtime_event_ledger import RuntimeEventLedger
ledger = RuntimeEventLedger(sys.argv[1])
runtime_events.set_runtime_event_sequence_floor(ledger.last_sequence)
event = runtime_events.build_runtime_event(
    event_type='session.status', payload={}, stream_id='a'
)
print(json.dumps(event))
"""
    events = [
        json.loads(
            subprocess.check_output(
                [sys.executable, "-c", script, str(path)], timeout=25
            ).splitlines()[-1]
        )
        for _ in range(2)
    ]
    assert events[0]["sequence"] == events[1]["sequence"] == 1
    assert events[0]["id"] != events[1]["id"]
    ledger = RuntimeEventLedger(path)
    assert ledger.extend(events) == 2
    assert ledger.extend(events) == 0
    assert ledger.last_sequence("a") == 2
    assert events[1]["sequence"] == 1
    replay = ledger.replay_after(events[0]["id"])
    assert [(r["id"], r["sequence"]) for r in replay.events] == [(events[1]["id"], 2)]


def test_multiple_sqlite_connections_reconcile_overlapping_batches(tmp_path):
    path = tmp_path / "multi.db"
    ledger = RuntimeEventLedger(path)
    assert ledger.last_sequence("shared") == 0
    writers = 6
    ready = threading.Barrier(writers)
    runtime_events.set_runtime_event_sequence_floor(ledger.last_sequence)

    def write(_: int) -> int:
        other = RuntimeEventLedger(path)
        batch = [{**_event("shared"), "sequence": i + 1} for i in range(6)]
        ready.wait(timeout=10)
        return other.extend([batch[0], *batch])

    with ThreadPoolExecutor(max_workers=writers) as pool:
        assert list(pool.map(write, range(writers))) == [6] * writers
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(
            "SELECT sequence, event_json FROM runtime_events ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    assert [sequence for sequence, _ in rows] == list(range(1, 6 * writers + 1))
    assert all(json.loads(record)["sequence"] == sequence for sequence, record in rows)


def test_cold_store_lookup_does_not_block_hot_streams():
    entered, release = threading.Event(), threading.Event()
    _event("warm")

    def lookup(_):
        entered.set()
        assert release.wait(4)
        return 41

    runtime_events.set_runtime_event_sequence_floor(lookup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(_event, "cold")
        assert entered.wait(2)
        try:
            assert pool.submit(_event, "warm").result(timeout=2)["sequence"] == 2
        finally:
            release.set()
        assert pending.result(timeout=2)["sequence"] == 42
