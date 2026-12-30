"""File boundaries, incremental repair and explicit persistence contracts."""

from __future__ import annotations

import gc
import json
import os
import weakref
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.core_runtime.session_lookup import close_session_stores, find_session_store
from penguin.system import session_manager
from penguin.system.conversation import ConversationSystem
from penguin.system.session_manager import SessionManager
from penguin.system.state import MessageCategory, Session, create_message
from penguin.web.services import session_view

if TYPE_CHECKING:
    from typing import TextIO


def _store(directory: Path) -> SessionManager:
    return SessionManager(str(directory), auto_save_interval=0)


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "../other",
        "..\\other",
        "dir/file",
        "dir\\file",
        "/absolute",
        "C:\\other",
        "abc:alternate",
        " leading",
        "trailing ",
        "x\n",
        "foo.bar",
        "session_index",
        "SeSSion_InDeX",
        "aux",
        "COM4",
        "nul",
        "Lpt1",
        "🌏",
        "k" * 231,
        "s\x00",
    ],
)
def test_invalid_name_rejected_before_io(tmp_path: Path, invalid: str) -> None:
    store = _store(tmp_path / "conversations")
    previous = store.index_path.read_bytes()
    sentinel = tmp_path / "other.json"
    sentinel.write_text("do not change", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid session ID"):
        store.load_session(invalid)
    with pytest.raises(ValueError, match="Invalid session ID"):
        store.save_session(Session(id=invalid))
    with pytest.raises(ValueError, match="Invalid session ID"):
        store.delete_session(invalid)
    with pytest.raises(ValueError, match="Invalid session ID"):
        store.request_save(Session(id=invalid))
    assert store.index_path.read_bytes() == previous
    assert sentinel.read_text(encoding="utf-8") == "do not change"
    assert store.sessions == {}


def test_linked_session_file_is_never_followed(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    root.mkdir()
    sentinel = tmp_path / "other.json"
    original = Session(id="safe").to_json()
    sentinel.write_text(original, encoding="utf-8")
    try:
        (root / "safe.json").symlink_to(sentinel)
    except OSError as exc:
        pytest.skip(f"Creating symbolic links is unavailable: {exc}")
    store = _store(root)
    assert not store.session_index
    with pytest.raises(ValueError, match="Unsafe session file"):
        store.load_session("safe")
    assert not store.save_session(Session(id="safe"))
    assert not store.delete_session("safe")
    assert sentinel.read_text(encoding="utf-8") == original
    assert not (root / "safe.json.bak").exists()


@pytest.mark.parametrize("suffix", [".json", ".json.bak"])
def test_unsafe_primary_or_backup_refused_before_modification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    # Exercise the rejection even on Windows without symlink creation rights.
    store = _store(tmp_path)
    unsafe = tmp_path / f"safe{suffix}"
    unsafe.write_text("untouched")
    is_link = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == unsafe or is_link(path))
    with pytest.raises(ValueError, match="Unsafe session file"):
        store.read_session("safe")
    assert not store.save_session(Session(id="safe"))
    assert not store.delete_session("safe")
    assert unsafe.read_text() == "untouched"


def test_repair_reads_only_changed_rows_and_drops_deleted_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(128):
        sid = f"s-{i}"
        (tmp_path / f"{sid}.json").write_text(Session(id=sid).to_json())
    initial = _store(tmp_path)
    assert len(initial.session_index) == 128
    # A damaged peer checkpoint need not be newer than the index. Catch a
    # same-mtime size change, a same-size timestamp change, a deletion and an add.
    changed = tmp_path / "s-1.json"
    previous_mtime = changed.stat().st_mtime_ns
    changed.write_text(Session(id="s-1", metadata={"title": "Repaired"}).to_json())
    os.utime(changed, ns=(previous_mtime, previous_mtime))
    touched = tmp_path / "s-2.json"
    os.utime(touched, ns=(previous_mtime, previous_mtime + 3_000_000_000))
    (tmp_path / "s-3.json").unlink()
    (tmp_path / "s-added.json").write_text(Session(id="s-added").to_json())
    (tmp_path / "invalid.name.json").write_text('{"ignored":true}')
    reads: list[str] = []
    load = json.load

    def counted(source: TextIO) -> Any:
        reads.append(Path(source.name).name)
        return load(source)

    monkeypatch.setattr(session_manager.json, "load", counted)
    repaired = _store(tmp_path)
    assert sorted(reads) == [
        "s-1.json",
        "s-2.json",
        "s-added.json",
        "session_index.json",
    ]
    assert set(repaired.session_index) == (set(initial.session_index) - {"s-3"}) | {
        "s-added"
    }
    assert repaired.session_index["s-1"]["title"] == "Repaired"
    assert all("_file_stat" not in row for row in repaired.list_sessions())
    reads.clear()
    assert _store(tmp_path).session_index == repaired.session_index
    assert reads == ["session_index.json"]


def test_legacy_index_migrates_without_reading_unchanged_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    assert store.save_session(Session(id="existing"))
    legacy = store.session_index["existing"].copy()
    legacy.pop("_file_stat")
    store.index_path.write_text(json.dumps({"existing": legacy, "../unsafe": {}}))
    load = json.load

    def only_index(source: TextIO) -> Any:
        assert Path(source.name) == store.index_path
        return load(source)

    monkeypatch.setattr(session_manager.json, "load", only_index)
    assert _store(tmp_path).session_index == store.session_index


def test_view_hydration_preserves_stamps_and_uses_store_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    item = store.create_session()
    stamp = store.session_index[item.id]["_file_stat"]
    original = session_view._index_entry_from_session

    def guarded(session: Session) -> dict[str, Any]:
        assert store._store_lock._is_owned()
        return original(session)

    monkeypatch.setattr(session_view, "_index_entry_from_session", guarded)
    session_view._hydrate_index_entry_from_session(
        SimpleNamespace(), store, {}, item.id
    )
    assert store.session_index[item.id]["_file_stat"] == stamp


def test_exact_read_distinguishes_missing_backup_and_corrupt(tmp_path: Path) -> None:
    store = _store(tmp_path)
    conversation = ConversationSystem(session_manager=store)
    original = conversation.session
    assert store.read_session("absent").status == "missing"
    assert not conversation.load("absent", require_existing_session=True)
    assert "absent" not in store.sessions
    (tmp_path / "broken.json").write_text(Session(id="../elsewhere").to_json())
    assert store.read_session("broken").status == "corrupt"
    assert not conversation.load("broken")
    assert conversation.session is store.current_session is original
    live = Session(id="backup-only")
    (tmp_path / "backup-only.json.bak").write_text(live.to_json())
    assert store.read_session(live.id).status == "backup"
    found, _ = find_session_store(SimpleNamespace(session_manager=store), live.id)
    assert found.id == live.id
    assert (tmp_path / "backup-only.json").is_file()


def test_evicted_object_and_deferred_edits_are_flushed_on_close(tmp_path: Path) -> None:
    store = SessionManager(
        str(tmp_path), auto_save_interval=60, max_sessions_in_memory=1
    )
    conversation = ConversationSystem(session_manager=store)
    first = conversation.session
    second = store.create_session()
    assert first.id not in store.sessions
    conversation.add_message("user", "kept even after eviction")
    assert first.id in store.sessions
    second.add_message(create_message("user", "deferred", MessageCategory.DIALOG))
    store.request_save(second, debounce_seconds=60)
    with pytest.raises(KeyError):
        store.mark_session_modified("no-object")
    assert "no-object" not in store._revisions
    close_session_stores(SimpleNamespace(session_manager=store))
    assert not store._auto_save_thread.is_alive()
    assert not store._pending_async_saves
    reader = _store(tmp_path)
    assert (
        reader.load_session(first.id).messages[-1].content == "kept even after eviction"
    )
    assert reader.load_session(second.id).messages[-1].content == "deferred"


def test_gc_does_not_write_dirty_data(tmp_path: Path) -> None:
    store = _store(tmp_path)
    session = store.create_session()
    session.metadata["title"] = "must not write during finalization"
    before = {file.name: file.read_bytes() for file in tmp_path.iterdir()}
    owner = weakref.ref(store)
    del store
    gc.collect()
    assert owner() is None
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == before


def test_delete_index_failure_and_delayed_save_do_not_resurrect_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    session = store.create_session()
    assert store.request_save(session, debounce_seconds=60)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_save_index", lambda _index: False)
        assert not store.delete_session(session.id)
        assert session.id in store.session_index
        assert session.id in store.sessions
        assert (tmp_path / f"{session.id}.json").exists()
    assert store.delete_session(session.id)
    store.close()
    assert _store(tmp_path).read_session(session.id).status == "missing"


def test_continuation_failure_keeps_original_in_memory_and_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    original = store.create_session()
    original.add_message(create_message("user", "preserve", MessageCategory.DIALOG))
    assert store.save_session(original)
    real_write = session_manager.atomic_write_text

    def reject_live_write(path: Path, text: str) -> None:
        if path.name == f"{original.id}.json":
            raise PermissionError("synthetic failure")
        real_write(path, text)

    monkeypatch.setattr(session_manager, "atomic_write_text", reject_live_write)
    with pytest.raises(OSError, match="continuation"):
        store.create_continuation_session(original)
    assert store.current_session is original
    assert store.sessions[original.id] == (original, True)
    reloaded = _store(tmp_path).load_session(original.id)
    assert reloaded.messages[0].content == "preserve"
    assert "continued_from" not in reloaded.metadata
