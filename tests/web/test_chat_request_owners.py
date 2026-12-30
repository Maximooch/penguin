"""Offline crash and contention checks for durable receipt ownership (SM-26)."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import HTTPException

from penguin.web.services import chat_requests
from penguin.web.services.chat_requests import (
    ChatRequestStore,
    execute_chat_request,
    runtime_instance_id,
)

if TYPE_CHECKING:
    from pathlib import Path


def _modify_owner(store: ChatRequestStore, sql: str) -> None:
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute(sql)


@pytest.mark.asyncio
async def test_crashed_owner_settles_once_and_does_not_authorize_replay(
    tmp_path: Path,
) -> None:
    store = ChatRequestStore(tmp_path / "receipts.sqlite3")
    claim = """
import os, sys
from pathlib import Path
from penguin.web.services.chat_requests import ChatRequestStore, runtime_instance_id
assert runtime_instance_id() != sys.argv[2]
assert ChatRequestStore(Path(sys.argv[1])).accept("s", "m", {"text": "hello"})
os._exit(0)
"""
    subprocess.run(
        [sys.executable, "-c", claim, str(store.path), runtime_instance_id()],
        check=True,
        timeout=30,
    )
    # A vanished process is only reconciled once its heartbeat also expires.
    assert store.lookup("s", "m") == {"state": "accepted"}
    _modify_owner(store, "UPDATE chat_request_owners SET heartbeat=0")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: store.lookup("s", "m"), range(12)))
    expected = {
        "session_id": "s",
        "response": "",
        "action_results": [],
        "status": "interrupted",
        "outcome_unknown": True,
        "recoverable": False,
    }
    receipt = {"state": "completed", "response": expected}
    assert results == [receipt] * 12
    store.complete("s", "m", {"response": "late success"})
    assert ChatRequestStore(store.path).cancel("s", "m") == receipt

    async def forbidden() -> dict[str, Any]:
        pytest.fail("A crashed request must never be re-executed")

    assert (
        await execute_chat_request(
            lambda: store, "s", "m", {"text": "hello"}, forbidden
        )
        == expected
    )
    with pytest.raises(HTTPException) as conflict:
        store.accept("s", "m", {"text": "different"})
    assert conflict.value.status_code == 409


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE chat_request_owners SET heartbeat=0",
        "UPDATE chat_request_owners SET heartbeat=0, owner_id='other'",
        "UPDATE chat_request_owners SET heartbeat=0, owner_id='other', "
        "owner_host='foreign-host', owner_pid=9999999",
        "DELETE FROM chat_request_owners",
    ],
    ids=["stale-live", "pid-reuse", "foreign-host", "legacy-row"],
)
def test_inconclusive_owner_stays_accepted(tmp_path: Path, sql: str) -> None:
    store = ChatRequestStore(tmp_path / "receipts.sqlite3")
    assert store.accept("s", "m", {})
    _modify_owner(store, sql)
    assert store.lookup("s", "m") == {"state": "accepted"}
    assert not store.accept("s", "m", {})


@pytest.mark.parametrize("settled", [False, True])
def test_stale_probe_cannot_beat_a_heartbeat_or_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settled: bool
) -> None:
    store = ChatRequestStore(tmp_path / "receipts.sqlite3")
    assert store.accept("s", "m", {})
    _modify_owner(store, "UPDATE chat_request_owners SET heartbeat=0")

    def racing_probe(_row: sqlite3.Row) -> bool:
        if settled:
            store.complete("s", "m", {"response": "real result"})
        else:
            store.heartbeat("s", "m")
        return True

    monkeypatch.setattr(chat_requests, "_owner_exited", racing_probe)
    assert store.lookup("s", "m") == (
        {"state": "completed", "response": {"response": "real result"}}
        if settled
        else {"state": "accepted"}
    )


@pytest.mark.asyncio
async def test_owner_refresh_stops_at_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ChatRequestStore(tmp_path / "receipts.sqlite3")
    observed = asyncio.Event()
    loop = asyncio.get_running_loop()
    heartbeat = store.heartbeat

    def refresh(*args: str) -> None:
        heartbeat(*args)
        loop.call_soon_threadsafe(observed.set)

    monkeypatch.setattr(chat_requests, "_HEARTBEAT_INTERVAL", 0.0)
    monkeypatch.setattr(store, "heartbeat", refresh)

    async def execute() -> dict[str, Any]:
        await asyncio.wait_for(observed.wait(), 3)
        return {"response": "done"}

    await execute_chat_request(lambda: store, "s", "m", {}, execute)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT * FROM chat_request_owners").fetchall() == []


def test_admission_rollback_never_hides_an_existing_receipt(tmp_path: Path) -> None:
    store = ChatRequestStore(tmp_path / "receipts.sqlite3")

    def reject() -> None:
        raise HTTPException(404, "missing")

    with pytest.raises(HTTPException):
        store.accept("s", "m", {}, reject)
    assert store.lookup("s", "m") == {"state": "absent"}
    assert store.accept("s", "m", {})
    store.complete("s", "m", {"response": "done"})
    assert not store.accept("s", "m", {}, reject)
    assert store.lookup("s", "m")["response"] == {"response": "done"}
    store.cancel("s", "cancelled")
    assert not store.accept("s", "cancelled", {}, reject)
    assert store.lookup("s", "cancelled")["response"]["status"] == "stopped"
