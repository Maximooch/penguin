"""A checkpoint id names a checkpoint that exists and holds the state it was taken of.

Covers SM-22: the id was returned before the file was written, an automatic
checkpoint serialised the live session later, workers could start in a
throwaway event loop and never run again, and an unreadable index was replaced
by an empty one on the next save.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.system.checkpoint_manager import (
    CheckpointConfig,
    CheckpointManager,
    CheckpointType,
)
from penguin.system.conversation import ConversationSystem
from penguin.system.state import Message, MessageCategory, Session

if TYPE_CHECKING:
    from pathlib import Path


def _manager(
    tmp_path: Path,
    *,
    config: CheckpointConfig | None = None,
    sessions: Any = None,
) -> CheckpointManager:
    if sessions is None:
        sessions = SimpleNamespace(
            current_session=None, session_index={}, load_session=lambda _id: None
        )
    return CheckpointManager(tmp_path, sessions, config=config)


def _session(*texts: str) -> Session:
    session = Session()
    for text in texts:
        session.add_message(
            Message(role="user", content=text, category=MessageCategory.DIALOG)
        )
    return session


def _stored_session(manager: CheckpointManager, checkpoint_id: str) -> dict[str, Any]:
    path = manager.checkpoints_path / f"{checkpoint_id}.json.gz"
    return json.loads(gzip.decompress(path.read_bytes()))["session"]


async def _wait_for_checkpoints(manager: CheckpointManager, count: int) -> None:
    for _ in range(100):
        if len(manager.checkpoint_index) >= count:
            return
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_returned_id_can_be_rolled_back_to_at_once(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    session = _session("hello")

    checkpoint_id = await manager.create_checkpoint(
        session, session.messages[-1], CheckpointType.MANUAL, name="before"
    )

    assert checkpoint_id is not None
    assert (manager.checkpoints_path / f"{checkpoint_id}.json.gz").exists()
    assert await manager.rollback_to_checkpoint(checkpoint_id) is True


@pytest.mark.asyncio
async def test_an_automatic_checkpoint_holds_the_conversation_as_it_was(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    conversation = ConversationSystem(checkpoint_manager=manager)

    first = conversation.add_message("user", "first", MessageCategory.DIALOG)
    conversation.add_message("assistant", "second", MessageCategory.DIALOG)
    await _wait_for_checkpoints(manager, 2)

    by_trigger = {
        metadata.message_id: checkpoint_id
        for checkpoint_id, metadata in manager.checkpoint_index.items()
    }
    stored = _stored_session(manager, by_trigger[first.id])
    assert [message["content"] for message in stored["messages"]] == ["first"]
    assert manager.checkpoint_index[by_trigger[first.id]].message_count == 1


def test_automatic_checkpoints_are_written_without_an_event_loop(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    conversation = ConversationSystem(checkpoint_manager=manager)

    conversation.add_message("user", "first", MessageCategory.DIALOG)
    conversation.add_message("assistant", "second", MessageCategory.DIALOG)

    assert len(manager.checkpoint_index) == 2
    for checkpoint_id in manager.checkpoint_index:
        assert (manager.checkpoints_path / f"{checkpoint_id}.json.gz").exists()


def test_checkpoints_work_from_successive_event_loops(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    session = _session("hello")

    ids = [
        asyncio.run(manager.create_checkpoint(session, session.messages[-1]))
        for _ in range(2)
    ]

    for checkpoint_id in ids:
        assert checkpoint_id in manager.checkpoint_index
        assert (manager.checkpoints_path / f"{checkpoint_id}.json.gz").exists()


@pytest.mark.asyncio
async def test_reload_does_not_offer_pruned_automatic_checkpoints(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    session = _session("keep this conversation")
    automatic = await manager.create_checkpoint(session, session.messages[-1])
    manual = await manager.create_checkpoint(
        session, session.messages[-1], CheckpointType.MANUAL, name="keep"
    )
    (manager.checkpoints_path / f"{automatic}.json.gz").unlink()
    assert automatic not in {item["id"] for item in manager.list_checkpoints()}

    reloaded = _manager(tmp_path)

    assert automatic not in reloaded.checkpoint_index
    assert manual in reloaded.checkpoint_index
    assert await reloaded.rollback_to_checkpoint(manual)


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="requires non-root POSIX directory permissions",
)
async def test_a_failed_write_returns_no_id(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    session = _session("hello")
    manager.checkpoints_path.chmod(0o500)
    try:
        failed = await manager.create_checkpoint(session, session.messages[-1])
    finally:
        manager.checkpoints_path.chmod(0o700)

    later = await manager.create_checkpoint(session, session.messages[-1])

    assert failed is None
    assert later is not None
    assert list(manager.checkpoint_index) == [later]


def _write_checkpoint_file(directory: Path, checkpoint_id: str) -> None:
    data = {
        "metadata": {
            "id": checkpoint_id,
            "type": "manual",
            "created_at": "2026-11-14T10:00:00",
            "session_id": "session_a",
            "message_id": "msg_a",
            "message_count": 1,
            "name": "kept",
            "description": None,
            "parent_checkpoint": None,
            "branch_point": None,
            "auto": False,
        },
        "session": _session("hello").to_dict(),
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{checkpoint_id}.json.gz").write_bytes(
        gzip.compress(json.dumps(data).encode("utf-8"))
    )


def test_an_unreadable_index_is_rebuilt_from_checkpoint_files(tmp_path: Path) -> None:
    checkpoints = tmp_path / "checkpoints"
    _write_checkpoint_file(checkpoints, "cp_kept")
    (checkpoints / "checkpoint_index.json").write_text("{not json")

    manager = _manager(tmp_path)

    assert [entry["id"] for entry in manager.list_checkpoints()] == ["cp_kept"]
    assert (checkpoints / "checkpoint_index.json.corrupt").read_text() == "{not json"


def test_one_bad_index_entry_does_not_drop_the_others(tmp_path: Path) -> None:
    checkpoints = tmp_path / "checkpoints"
    checkpoints.mkdir()
    good = {
        "id": "cp_good",
        "type": "manual",
        "created_at": "2026-11-14T10:00:00",
        "session_id": "session_a",
        "message_id": "msg_a",
        "message_count": 1,
    }
    (checkpoints / "checkpoint_index.json").write_text(
        json.dumps({"cp_good": good, "cp_bad": {**good, "type": "nonsense"}})
    )
    for checkpoint_id in ("cp_good", "cp_bad"):
        (checkpoints / f"{checkpoint_id}.json.gz").write_bytes(
            gzip.compress(json.dumps({"metadata": good}).encode())
        )

    manager = _manager(tmp_path)

    assert list(manager.checkpoint_index) == ["cp_good"]


@pytest.mark.asyncio
async def test_background_auto_writes_enforce_cap_and_preserve_protected_points(
    tmp_path: Path,
) -> None:
    session = _session("seed")
    canonical_dir = tmp_path / "conversations"
    canonical_dir.mkdir(parents=True)
    canonical_file = canonical_dir / f"{session.id}.json"
    canonical_payload = session.to_json()
    canonical_file.write_text(canonical_payload, encoding="utf-8")

    sessions = SimpleNamespace(
        current_session=session,
        session_index={session.id: {}},
        load_session=lambda _id: session,
    )
    manager = _manager(
        tmp_path,
        config=CheckpointConfig(max_auto_checkpoints=2),
        sessions=sessions,
    )

    manual_id = await manager.create_checkpoint(
        session, session.messages[-1], CheckpointType.MANUAL, name="manual-save"
    )
    branch_id = await manager.branch_from_checkpoint(
        manual_id, name="experiment-branch"
    )
    assert manual_id is not None
    assert branch_id is not None
    sessions.current_session = session

    rollback_target = await manager.create_checkpoint(
        session, session.messages[-1], CheckpointType.MANUAL, name="rollback-target"
    )
    assert rollback_target is not None
    assert await manager.rollback_to_checkpoint(rollback_target) is True
    rollback_ids = [
        cp_id
        for cp_id, meta in manager.checkpoint_index.items()
        if meta.type == CheckpointType.ROLLBACK
    ]
    assert len(rollback_ids) == 1
    rollback_id = rollback_ids[0]
    sessions.current_session = session

    # Write five automatic checkpoints via the normal background path and await each.
    auto_ids: list[str] = []
    for index in range(1, 6):
        msg = Message(
            role="user", content=f"auto-{index}", category=MessageCategory.DIALOG
        )
        session.add_message(msg)
        task = manager.checkpoint_in_background(session, msg)
        assert task is not None
        cp_id = await task
        assert cp_id is not None
        auto_ids.append(cp_id)

    remaining_auto = [
        cp_id
        for cp_id, meta in manager.checkpoint_index.items()
        if meta.type == CheckpointType.AUTO
    ]
    assert set(remaining_auto) == set(auto_ids[-2:])
    for pruned_id in auto_ids[:-2]:
        assert not (manager.checkpoints_path / f"{pruned_id}.json.gz").exists()

    # Non-auto restore points and canonical history remain intact.
    for protected_id in (manual_id, branch_id, rollback_id, *auto_ids[-2:]):
        assert protected_id in manager.checkpoint_index
        assert (manager.checkpoints_path / f"{protected_id}.json.gz").is_file()
    assert canonical_file.read_text(encoding="utf-8") == canonical_payload

    # Persisted index matches disk after reload, and all protected points still load.
    reloaded = _manager(
        tmp_path,
        config=CheckpointConfig(max_auto_checkpoints=2),
        sessions=sessions,
    )
    reloaded_auto = [
        cp_id
        for cp_id, meta in reloaded.checkpoint_index.items()
        if meta.type == CheckpointType.AUTO
    ]
    assert set(reloaded_auto) == set(auto_ids[-2:])
    for restore_id in (manual_id, branch_id, rollback_id, auto_ids[-1]):
        assert await reloaded.rollback_to_checkpoint(restore_id) is True


@pytest.mark.asyncio
async def test_auto_retention_runs_off_hot_path_and_coalesces_burst_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path, config=CheckpointConfig(max_auto_checkpoints=2))
    conversation = ConversationSystem(checkpoint_manager=manager)

    main_thread = threading.get_ident()
    unlink_threads: list[int] = []
    real_unlink = manager._unlink_checkpoint_files

    def tracked_unlink(checkpoint_ids: list[str]) -> list[str]:
        unlink_threads.append(threading.get_ident())
        return real_unlink(checkpoint_ids)

    monkeypatch.setattr(manager, "_unlink_checkpoint_files", tracked_unlink)

    for index in range(1, 7):
        conversation.add_message("user", f"burst-{index}", MessageCategory.DIALOG)

    # Hot message-write path must not run cleanup synchronously.
    assert unlink_threads == []
    assert len(manager._pending_writes) == 6

    await asyncio.gather(*list(manager._pending_writes))

    auto_entries = sorted(
        (
            meta
            for meta in manager.checkpoint_index.values()
            if meta.type == CheckpointType.AUTO
        ),
        key=lambda meta: meta.created_at,
    )
    assert len(auto_entries) == 2
    assert [meta.message_count for meta in auto_entries] == [5, 6]
    assert len(list(manager.checkpoints_path.glob("*.json.gz"))) == 2
    assert unlink_threads
    assert all(tid != main_thread for tid in unlink_threads)


def test_auto_retention_enforces_cap_without_an_event_loop(tmp_path: Path) -> None:
    manager = _manager(tmp_path, config=CheckpointConfig(max_auto_checkpoints=2))
    session = _session("manual-seed")
    manual_id = asyncio.run(
        manager.create_checkpoint(
            session, session.messages[-1], CheckpointType.MANUAL, name="keep"
        )
    )
    assert manual_id is not None

    conversation = ConversationSystem(checkpoint_manager=manager)
    for index in range(1, 6):
        conversation.add_message("user", f"sync-{index}", MessageCategory.DIALOG)

    auto_ids = [
        cp_id
        for cp_id, meta in manager.checkpoint_index.items()
        if meta.type == CheckpointType.AUTO
    ]
    assert len(auto_ids) == 2
    assert manual_id in manager.checkpoint_index
    assert len(list(manager.checkpoints_path.glob("*.json.gz"))) == 3
    assert asyncio.run(manager.rollback_to_checkpoint(manual_id)) is True


@pytest.mark.asyncio
async def test_auto_retention_preserves_active_session_and_branch_ancestor(
    tmp_path: Path,
) -> None:
    active_session = _session("active-turn")
    other_session = _session("other-seed")
    sessions = SimpleNamespace(
        current_session=active_session,
        session_index={active_session.id: {}, other_session.id: {}},
        load_session=lambda sid: (
            active_session if sid == active_session.id else other_session
        ),
    )
    manager = _manager(
        tmp_path,
        config=CheckpointConfig(max_auto_checkpoints=2),
        sessions=sessions,
    )

    active_cp = await manager.create_checkpoint(
        active_session, active_session.messages[-1], CheckpointType.AUTO
    )
    assert active_cp is not None
    # Age the active session's checkpoint past max_age_days; it must still survive.
    manager.checkpoint_index[active_cp].created_at = (
        datetime.now() - timedelta(days=45)
    ).isoformat()

    # With only active_cp protected and cap=2, other_session's newest checkpoint
    # shares the cap with active_cp while older ones are pruned.
    first_wave: list[str] = []
    for index in range(1, 5):
        msg = Message(
            role="user", content=f"wave1-{index}", category=MessageCategory.DIALOG
        )
        other_session.add_message(msg)
        task = manager.checkpoint_in_background(other_session, msg)
        assert task is not None
        cp_id = await task
        assert cp_id is not None
        first_wave.append(cp_id)

    assert set(manager.checkpoint_index) == {active_cp, first_wave[-1]}
    assert await manager.rollback_to_checkpoint(active_cp) is True
    assert await manager.rollback_to_checkpoint(first_wave[-1]) is True

    # Protect a branch ancestor too: both active_cp and branch_ancestor survive
    # subsequent auto writes from other_session.
    sessions.current_session = active_session
    branch_ancestor = first_wave[-1]
    active_session.metadata["branched_from"] = branch_ancestor
    second_wave: list[str] = []
    for index in range(1, 4):
        msg = Message(
            role="user", content=f"wave2-{index}", category=MessageCategory.DIALOG
        )
        other_session.add_message(msg)
        task = manager.checkpoint_in_background(other_session, msg)
        assert task is not None
        cp_id = await task
        assert cp_id is not None
        second_wave.append(cp_id)

    assert active_cp in manager.checkpoint_index
    assert branch_ancestor in manager.checkpoint_index
    for pruned in second_wave:
        assert pruned not in manager.checkpoint_index
        assert not (manager.checkpoints_path / f"{pruned}.json.gz").exists()
    assert await manager.rollback_to_checkpoint(branch_ancestor) is True


@pytest.mark.asyncio
async def test_auto_retention_prunes_age_expired_without_eroding_retained_window(
    tmp_path: Path,
) -> None:
    manager = _manager(
        tmp_path,
        config=CheckpointConfig(
            max_auto_checkpoints=10,
            retention={"keep_all_hours": 1, "keep_every_nth": 2, "max_age_days": 7},
        ),
    )
    session = _session("s0")
    expired_id = await manager.create_checkpoint(session, session.messages[-1])
    aged_id_a = await manager.create_checkpoint(session, session.messages[-1])
    aged_id_b = await manager.create_checkpoint(session, session.messages[-1])
    assert expired_id and aged_id_a and aged_id_b

    manager.checkpoint_index[expired_id].created_at = (
        datetime.now() - timedelta(days=10)
    ).isoformat()
    manager.checkpoint_index[aged_id_a].created_at = (
        datetime.now() - timedelta(hours=5)
    ).isoformat()
    manager.checkpoint_index[aged_id_b].created_at = (
        datetime.now() - timedelta(hours=4)
    ).isoformat()

    for index in range(2):
        msg = Message(
            role="user", content=f"fresh-{index}", category=MessageCategory.DIALOG
        )
        session.add_message(msg)
        task = manager.checkpoint_in_background(session, msg)
        assert task is not None
        await task

    assert expired_id not in manager.checkpoint_index
    assert not (manager.checkpoints_path / f"{expired_id}.json.gz").exists()
    assert aged_id_a in manager.checkpoint_index
    assert aged_id_b in manager.checkpoint_index


@pytest.mark.asyncio
async def test_explicit_cleanup_handles_partial_retention_and_utc_timestamps(
    tmp_path: Path,
) -> None:
    manager = _manager(
        tmp_path,
        config=CheckpointConfig(
            max_auto_checkpoints=5,
            retention={"keep_all_hours": 24, "max_age_days": 30},
        ),
    )
    session = _session("hello")
    ids: list[str] = []
    for _ in range(4):
        cp_id = await manager.create_checkpoint(session, session.messages[-1])
        assert cp_id is not None
        ids.append(cp_id)

    # Set oldest to an explicit UTC 'Z' timestamp older than max_age_days, then
    # tighten the cap to 3. Explicit cleanup should delete only the expired entry
    # and must not over-delete any of the 3 remaining recent checkpoints.
    manager.checkpoint_index[ids[0]].created_at = "2020-01-01T00:00:00Z"
    manager.config.max_auto_checkpoints = 3

    cleaned = await manager.cleanup_old_checkpoints()
    assert cleaned == 1
    assert ids[0] not in manager.checkpoint_index
    assert set(ids[1:]) == set(manager.checkpoint_index)


@pytest.mark.asyncio
async def test_auto_retention_handles_unlink_failure_without_spinning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path, config=CheckpointConfig(max_auto_checkpoints=1))
    session = _session("seed")
    first_id = await manager.create_checkpoint(session, session.messages[-1])
    assert first_id is not None

    real_unlink = manager._unlink_checkpoint_files

    def fail_for_first(checkpoint_ids: list[str]) -> list[str]:
        allowed = [cp_id for cp_id in checkpoint_ids if cp_id != first_id]
        return real_unlink(allowed)

    monkeypatch.setattr(manager, "_unlink_checkpoint_files", fail_for_first)

    msg = Message(role="user", content="second", category=MessageCategory.DIALOG)
    session.add_message(msg)
    task = manager.checkpoint_in_background(session, msg)
    assert task is not None
    second_id = await task

    # Write succeeds and is indexed even if pruning the older file failed.
    assert second_id is not None
    assert first_id in manager.checkpoint_index
    assert second_id in manager.checkpoint_index
    reloaded = _manager(tmp_path, config=CheckpointConfig(max_auto_checkpoints=1))
    assert second_id in reloaded.checkpoint_index


@pytest.mark.asyncio
async def test_wait_for_index_flush_waits_for_staged_payload_before_lock(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path, config=CheckpointConfig(max_auto_checkpoints=5))
    session = _session("staged")
    metadata = manager._new_metadata(
        session, session.messages[-1], CheckpointType.AUTO, None, None
    )
    snapshot = manager._serialise(metadata, session)
    assert snapshot is not None
    manager._write_checkpoint_file(metadata.id, snapshot)

    # Simulate Task A staging the index payload and clearing _index_dirty
    # before its worker thread has acquired _index_write_lock.
    manager.checkpoint_index[metadata.id] = metadata
    manager._index_dirty = True
    manager._stage_index_payload()
    assert manager._index_dirty is False
    assert manager._index_write_lock.locked() is False
    assert not manager.index_path.exists()

    # Task B entering _wait_for_index_flush in this window must flush to disk
    # rather than returning before checkpoint_index.json exists.
    await manager._wait_for_index_flush()

    assert manager.index_path.is_file()
    persisted = json.loads(manager.index_path.read_text(encoding="utf-8"))
    assert metadata.id in persisted
