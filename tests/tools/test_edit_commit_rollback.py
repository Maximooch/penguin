"""SM-56. Staged writes, stale-file checks and guarded rollback."""

from __future__ import annotations

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import TYPE_CHECKING, Any

import pytest

from penguin.system import atomic_storage
from penguin.tools.editing.observation import capture_edits
from penguin.tools.editing.service import EditService
from penguin.tools.editing.transaction import FileSnapshot

if TYPE_CHECKING:
    from pathlib import Path


def _files(root: Path) -> tuple[Path, Path]:
    first, second = root / "a.txt", root / "b.txt"
    first.write_bytes(b"a old\r\n")
    second.write_bytes(b"b old\n")
    return first, second


_PATCH = """*** Begin Patch
*** Update File: a.txt
@@
-a old
+a new
*** Update File: b.txt
@@
-b old
+b new
*** End Patch
"""


def _clean(root: Path) -> None:
    assert not list(root.rglob(".penguin-edit-*.tmp"))
    assert not list(root.rglob("*.bak"))


def test_file_that_failed_mid_write_is_never_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _files(tmp_path)
    original = FileSnapshot.read(first), FileSnapshot.read(second)
    sync = os.fsync
    calls = 0

    def truncate_second(descriptor: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            os.ftruncate(descriptor, 2)
            assert FileSnapshot.read(first) == original[0]
            assert FileSnapshot.read(second) == original[1]
            raise OSError("disk full")
        sync(descriptor)

    monkeypatch.setattr(os, "fsync", truncate_second)
    with capture_edits() as committed:
        result = EditService(str(tmp_path)).apply_patch(_PATCH)
    assert not result.ok and "disk full" in str(result)
    assert not committed
    assert (FileSnapshot.read(first), FileSnapshot.read(second)) == original
    _clean(tmp_path)


def test_later_replace_failure_rolls_back_exact_bytes_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _files(tmp_path)
    first.chmod(0o750)
    before = first.stat()
    replace = os.replace
    published = []

    def fail_second(source: Path, destination: Path) -> None:
        assert source.parent == destination.parent
        if destination == second:
            assert first.read_bytes() == b"a new\r\n"
            assert second.read_bytes() == b"b old\n"
            raise OSError("injected replacement failure")
        published.append(source.read_bytes())
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_second)
    with capture_edits() as committed:
        result = EditService(str(tmp_path)).apply_patch(_PATCH)
        assert not result.ok and result.data["rollback_performed"]
    assert not committed
    assert published == [b"a new\r\n", b"a old\r\n"]
    assert first.read_bytes() == b"a old\r\n"
    assert first.stat().st_mode == before.st_mode
    assert first.stat().st_mtime_ns == before.st_mtime_ns
    assert second.read_bytes() == b"b old\n"
    _clean(tmp_path)


@pytest.mark.parametrize("change", ["same_size", "mtime", "replace", "delete"])
def test_stale_second_preimage_stops_the_entire_plan_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    first, second = _files(tmp_path)
    prior = FileSnapshot.read(first)
    service = EditService(str(tmp_path))
    commit = service._commit_text_changes

    def concurrent_write(*args: Any, **kwargs: Any) -> Any:
        stamp = second.stat().st_mtime_ns
        if change == "same_size":
            second.write_bytes(b"other\n")
            os.utime(second, ns=(stamp, stamp))
        elif change == "mtime":
            os.utime(second, ns=(stamp, stamp + 2_000_000_000))
        elif change == "replace":
            other = tmp_path / "other"
            other.write_bytes(second.read_bytes())
            os.utime(other, ns=(stamp, stamp))
            os.replace(other, second)
        else:
            second.unlink()
        return commit(*args, **kwargs)

    monkeypatch.setattr(service, "_commit_text_changes", concurrent_write)
    result = service.apply_patch(_PATCH)
    assert not result.ok and result.data["stale"]
    assert "Read it again" in result.message
    assert FileSnapshot.read(first) == prior
    if change == "delete":
        assert not second.exists()
    else:
        assert second.read_bytes() == (
            b"other\n" if change == "same_size" else b"b old\n"
        )
    _clean(tmp_path)


@pytest.mark.parametrize("entry", ["edit", "multi", "write"])
def test_staleness_is_measured_when_the_parser_reads_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    first, second = _files(tmp_path)
    service = EditService(str(tmp_path))
    commit = EditService._commit_text_changes

    def replace_input(instance: EditService, *args: Any, **kwargs: Any) -> Any:
        first.write_bytes(b"user version\n")
        return commit(instance, *args, **kwargs)

    monkeypatch.setattr(EditService, "_commit_text_changes", replace_input)
    if entry == "edit":
        assert not service.edit_file("a.txt", "old", "new").ok
    elif entry == "multi":
        hunks = [{"old_string": "old", "new_string": "new"}]
        assert not service.edit_file("a.txt", edits=hunks).ok
    else:
        assert not service.write_file("a.txt", "new").ok
    assert first.read_bytes() == b"user version\n"
    assert second.read_bytes() == b"b old\n"
    _clean(tmp_path)


def test_rollback_does_not_overwrite_a_third_party_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _files(tmp_path)
    replace = os.replace

    def change_first(source: Path, destination: Path) -> None:
        if destination == second:
            first.write_bytes(b"concurrent writer")
            raise OSError("second failed")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", change_first)
    result = EditService(str(tmp_path)).apply_patch(_PATCH)
    assert not result.ok and "Could not safely roll back" in result.message
    assert result.data["rollback_failed"] == [str(first)]
    assert not result.data["rollback_performed"]
    assert first.read_bytes() == b"concurrent writer"
    assert second.read_bytes() == b"b old\n"
    _clean(tmp_path)


def test_during_sharing_retry_recheck_preimage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _files(tmp_path)
    replace = os.replace
    attempts = 0

    def sharing_error(source: Path, destination: Path) -> None:
        nonlocal attempts
        if destination == second:
            attempts += 1
            second.write_bytes(b"changed while blocked")
            raise PermissionError("sharing conflict")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", sharing_error)
    monkeypatch.setattr(atomic_storage, "_sharing_violation", lambda *_: True)
    result = EditService(str(tmp_path)).apply_patch(_PATCH)
    assert not result.ok and result.data["stale"] and attempts == 1
    assert result.data["rollback_performed"]
    assert first.read_bytes() == b"a old\r\n"
    assert second.read_bytes() == b"changed while blocked"
    _clean(tmp_path)


def test_move_and_creation_are_undone_on_late_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _files(tmp_path)
    replace = os.replace

    def fail(source: Path, destination: Path) -> None:
        if destination == second:
            assert not first.exists()
            assert (tmp_path / "renamed").read_bytes() == b"a new\r\n"
            assert (tmp_path / "created").read_bytes() == b""
            raise OSError("late failure")
        replace(source, destination)

    patch = _PATCH.replace(
        "*** Update File: a.txt", "*** Update File: a.txt\n*** Move to: renamed"
    )
    patch = patch.replace(
        "*** Update File: b.txt", "*** Add File: created\n*** Update File: b.txt"
    )
    monkeypatch.setattr(os, "replace", fail)
    result = EditService(str(tmp_path)).apply_patch(patch)
    assert not result.ok and result.data["rollback_performed"]
    assert first.read_bytes() == b"a old\r\n"
    assert set(tmp_path.iterdir()) == {first, second}


def test_never_clobber_a_newly_appeared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "new"
    publish_new = "rename" if os.name == "nt" else "link"
    publish = getattr(os, publish_new)

    def create_first(source: Path, destination: Path) -> None:
        target.write_bytes(b"won race")
        publish(source, destination)

    monkeypatch.setattr(os, publish_new, create_first)
    result = EditService(str(tmp_path)).write_file("new", "mine")
    assert not result.ok
    assert target.read_bytes() == b"won race"
    _clean(tmp_path)


def test_two_concurrent_editors_of_same_preimage_only_one_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = _files(tmp_path)
    barrier = Barrier(2)
    commit = EditService._commit_text_changes

    def plan(instance: EditService, *args: Any, **kwargs: Any) -> Any:
        barrier.wait(timeout=5)
        return commit(instance, *args, **kwargs)

    def apply(word: str) -> bool:
        return EditService(str(tmp_path)).edit_file("a.txt", "old", word).ok

    monkeypatch.setattr(EditService, "_commit_text_changes", plan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(apply, ["one", "two"])) == [False, True]
    assert first.read_bytes() in {b"a one\r\n", b"a two\r\n"}
    _clean(tmp_path)


def test_success_preserves_executable_mode_and_line_endings(tmp_path: Path) -> None:
    first, second = _files(tmp_path)
    first.chmod(0o750)
    mode = stat.S_IMODE(first.stat().st_mode)
    with capture_edits() as committed:
        result = EditService(str(tmp_path)).apply_patch(_PATCH)
    assert result.ok and len(committed) == 2
    assert stat.S_IMODE(first.stat().st_mode) == mode
    assert first.read_bytes() == b"a new\r\n"
    assert second.read_bytes() == b"b new\n"
    _clean(tmp_path)


def test_windows_script_suffix_is_not_a_permission_change(tmp_path: Path) -> None:
    target = tmp_path / "script.cmd"
    target.write_bytes(b"echo one\r\n")
    result = EditService(str(tmp_path)).edit_file("script.cmd", "one", "two")
    assert result.ok and target.read_bytes() == b"echo two\r\n"


def test_stage_tampering_is_detected_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _files(tmp_path)
    sync = os.fsync
    count = 0

    def rewrite_staged(descriptor: int) -> None:
        nonlocal count
        count += 1
        sync(descriptor)
        if count == 2:
            for sibling in tmp_path.glob(".penguin-edit-*.tmp"):
                if sibling.read_bytes() == b"a new\r\n":
                    sibling.write_bytes(b"forged\n")

    monkeypatch.setattr(os, "fsync", rewrite_staged)
    result = EditService(str(tmp_path)).apply_patch(_PATCH)
    assert not result.ok and result.data["stale"]
    assert first.read_bytes() == b"a old\r\n" and second.read_bytes() == b"b old\n"
    _clean(tmp_path)


def test_read_only_target_is_not_replaced(tmp_path: Path) -> None:
    first, _ = _files(tmp_path)
    first.chmod(stat.S_IREAD)
    try:
        assert not EditService(str(tmp_path)).write_file("a.txt", "new").ok
        assert first.read_bytes() == b"a old\r\n"
    finally:
        first.chmod(stat.S_IREAD | stat.S_IWRITE)
    _clean(tmp_path)
