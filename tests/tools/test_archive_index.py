"""Index hints must never outrank the current, authorized JSON bytes."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from penguin.cli.entrypoint import main
from penguin.security.approval_owner import approval_owner_scope
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.core import (
    archive_cache,
    archive_index,
    conversation_archive as archive,
)
from penguin.tools.core.archive_cache import ArchiveCache

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(home))
    root = tmp_path / "workspace"
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(root))
    for key in ("PENGUIN_PROVIDER_CREDENTIALS_STORE", "PENGUIN_PROVIDER_AUTH_STORE"):
        monkeypatch.setenv(key, str(home / f"{key}.json"))
    (root / "conversations").mkdir(parents=True)
    return root


@pytest.fixture
def cache(workspace: Path) -> ArchiveCache:
    if not archive_index._supported():
        pytest.skip("SQLite snapshot support unavailable")
    try:
        with closing(sqlite3.connect(":memory:")) as database:
            database.execute(
                "CREATE VIRTUAL TABLE test USING fts5(t,tokenize='trigram')"
            )
    except sqlite3.Error:
        pytest.skip("SQLite FTS5 trigram tokenizer unavailable")
    return ArchiveCache.for_root(workspace / "conversations")


def _save(workspace: Path, name: str, text: str) -> Path:
    path = workspace / "conversations" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": path.stem,
                "created_at": "2026-01-02",
                "messages": [
                    {"role": "user", "content": text},
                    {"role": "assistant", "content": "assistant text"},
                    {"role": "system", "content": "never index"},
                    {
                        "role": "user",
                        "content": "hidden message",
                        "metadata": {"visibility": "internal"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_cli_creates_only_derived_private_state_and_clear_is_idempotent(
    workspace: Path, cache: ArchiveCache, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _save(workspace, "agent/old", "find me")
    original = source.read_bytes(), source.stat().st_mtime_ns
    scan = archive.search(workspace, "find")
    assert not cache.database.exists()
    command = ["archive", "refresh", "--workspace", str(workspace), "--json"]
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out) == {
        "operation": "refresh",
        "sessions": 1,
        "messages": 2,
        "skipped": 0,
    }
    assert not cache.database.is_relative_to(workspace)
    if os.name == "posix":
        for path in (cache.key, cache.signature, cache.database):
            assert path.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(cache.load())
        assert list(db.execute("SELECT body FROM terms")) == [(None,), (None,)]
        assert list(db.execute("SELECT position FROM messages")) == [(0,), (1,)]
    assert archive.search(workspace, "find") == scan
    for expected in (True, False):
        assert main(["archive", "clear", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "operation": "clear",
            "removed": expected,
        }
    assert not any(
        path.exists() for path in (cache.key, cache.signature, cache.database)
    )
    assert original == (source.read_bytes(), source.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "text",
    [
        "A short",
        "ß",
        "Straße",
        "hello AND world",
        'a"b',
        'AND "or"',
        "(*)",
        "🙂漢字",
        "test* -x",
        "no match",
    ],
)
def test_index_and_literal_scan_agree(
    workspace: Path, cache: ArchiveCache, text: str
) -> None:
    _save(workspace, "first", text + " plus " + text)
    _save(workspace, "agent/other", text.upper())
    _save(workspace, "nonmatch", "unrelated")
    options = {
        "roles": ["user"],
        "date_from": "2026-01-02",
        "date_to": "2026-01-02",
    }
    plain = archive.search(workspace, text, **options)
    exact = archive.search(workspace, text, case_sensitive=True)
    assert archive.refresh_index(workspace)["sessions"] == 3
    if len(text.casefold()) >= 3:
        assert archive_index.load_plan(workspace / "conversations", text)
    assert archive.search(workspace, text, **options) == plain
    assert archive.search(workspace, text, case_sensitive=True) == exact


def test_unchanged_negative_candidates_skip_json_parsing(
    workspace: Path, cache: ArchiveCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(workspace, "hit", "unique needle")
    _save(workspace, "miss", "unrelated")
    archive.refresh_index(workspace)
    decode = Mock(wraps=archive._decode)
    monkeypatch.setattr(archive, "_decode", decode)
    result = archive.search(workspace, "unique")
    assert [row["session_id"] for row in result["results"]] == ["hit"]
    assert [call.args[0].stem for call in decode.call_args_list] == ["hit"]


@pytest.mark.parametrize("replace", [True, False])
def test_edit_same_size_timestamp_and_new_or_removed_files(
    workspace: Path, cache: ArchiveCache, replace: bool
) -> None:
    old = _save(workspace, "old", "alpha")
    removed = _save(workspace, "removed", "alpha")
    stamp = old.stat()
    archive.refresh_index(workspace)
    if replace:
        replacement = _save(workspace, "tmp", "bravo")
        replacement.write_bytes(replacement.read_bytes().replace(b'"tmp"', b'"old"'))
        replacement.replace(old)
    else:
        _save(workspace, "old", "bravo")
    os.utime(old, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert stamp.st_size == old.stat().st_size
    removed.unlink()
    _save(workspace, "agent/new", "bravo")
    assert not archive.search(workspace, "alpha")["results"]
    assert {r["session_id"] for r in archive.search(workspace, "bravo")["results"]} == {
        "old",
        "new",
    }
    assert archive.refresh_index(workspace)["sessions"] == 2
    assert len(archive.search(workspace, "bravo")["results"]) == 2


@pytest.mark.parametrize(
    "tampered", ["database", "signature", "key", "linked", "swapped"]
)
def test_untrusted_snapshot_never_reaches_sqlite(
    workspace: Path, cache: ArchiveCache, monkeypatch: pytest.MonkeyPatch, tampered: str
) -> None:
    _save(workspace, "current", "canonical")
    archive.refresh_index(workspace)
    if tampered == "linked":
        another = workspace.parent / "other"
        another.hardlink_to(cache.database)
    elif tampered == "swapped":
        other = workspace.parent / "foreign"
        _save(other, "private", "synthetic secret")
        archive.refresh_index(other)
        foreign = ArchiveCache.for_root(other / "conversations")
        for key in ("key", "signature", "database"):
            getattr(cache, key).write_bytes(getattr(foreign, key).read_bytes())
    else:
        path = getattr(cache, tampered)
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(raw)
    sqlite = Mock(side_effect=AssertionError("Opened a modified database"))
    monkeypatch.setattr(archive_index, "_database", sqlite)
    assert (
        archive.search(workspace, "canonical")["results"][0]["session_id"] == "current"
    )
    assert not archive.search(workspace, "synthetic")["results"]
    sqlite.assert_not_called()
    if tampered == "linked":
        with pytest.raises(OSError):
            archive.clear_index(workspace)
        assert another.is_file()


def test_interrupted_publication_falls_back_and_refresh_recovers(
    workspace: Path, cache: ArchiveCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(workspace, "old", "first")
    archive.refresh_index(workspace)
    _save(workspace, "old", "second")
    publish = archive_cache._publish

    def interrupt(path: Path, content: bytes) -> None:
        if path == cache.signature:
            raise OSError("interrupted")
        publish(path, content)

    with monkeypatch.context() as patched:
        patched.setattr(archive_cache, "_publish", interrupt)
        with pytest.raises(OSError):
            archive.refresh_index(workspace)
    assert archive_index.load_plan(workspace / "conversations", "second") is None
    assert archive.search(workspace, "second")["results"]
    archive.refresh_index(workspace)
    assert archive_index.load_plan(workspace / "conversations", "second") is not None


def test_link_swap_after_indexing_never_exposes_outside_content(
    workspace: Path, cache: ArchiveCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _save(workspace, "old", "previous")
    outside = _save(workspace.parent / "other", "old", "private")
    archive.refresh_index(workspace)
    original = archive._open_archive_file

    @contextmanager
    def redirect(path: Path) -> Iterator[int]:
        path.unlink()
        if os.name == "nt":
            path.hardlink_to(outside)
        else:
            path.symlink_to(outside)
        with original(path) as descriptor:
            yield descriptor

    monkeypatch.setattr(archive, "_open_archive_file", redirect)
    assert not archive.search(workspace, "private")["results"]
    assert not archive.search(workspace, "previous")["results"]
    assert source.exists()


def test_unindexable_sessions_still_use_the_literal_scanner(
    workspace: Path, cache: ArchiveCache
) -> None:
    _save(workspace, "embedded-zero", "a\x00needle")
    _save(workspace, "large", "a" * (archive_index._MAX_MESSAGE_CHARS + 1) + "needle")
    (workspace / "conversations" / "broken.json").write_bytes(b"{")
    assert archive.refresh_index(workspace) == {
        "messages": 0,
        "sessions": 0,
        "skipped": 3,
    }
    assert len(archive.search(workspace, "needle")["results"]) == 2


def test_missing_fts_support_keeps_direct_json_search(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(workspace, "old", "legacy")
    monkeypatch.setattr(archive_index, "_supported", lambda: False)
    with pytest.raises(RuntimeError, match="FTS5"):
        archive.refresh_index(workspace)
    assert archive.search(workspace, "legacy")["results"]
    assert main(["archive", "refresh"]) == 1


def test_only_a_local_operator_can_refresh_or_clear(workspace: Path) -> None:
    _save(workspace, "old", "private")
    for scope in (
        approval_owner_scope("tenant"),
        execution_context_scope(ExecutionContext(request_id="r")),
    ):
        with scope:
            with pytest.raises(PermissionError):
                archive.refresh_index(workspace)
            with pytest.raises(PermissionError):
                archive.clear_index(workspace)
    with approval_owner_scope("tenant"), pytest.raises(PermissionError):
        archive.search(workspace, "private")
