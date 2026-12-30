"""Compatibility diff APIs use the same guarded file transaction."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import pytest

from penguin.tools.core.support import (
    apply_diff_to_file,
    apply_unified_patch,
    generate_diff_patch,
)
from penguin.tools.editing.service import EditService
from penguin.tools.editing.transaction import FileSnapshot
from penguin.tools.multiedit import MultiEdit
from tests.tools.test_edit_commit_rollback import _clean, _files

if TYPE_CHECKING:
    from pathlib import Path


def _legacy() -> str:
    return "".join(
        f"{name}.txt:\n"
        + generate_diff_patch(f"{name} old\n", f"{name} new\n", f"{name}.txt")
        for name in ("a", "b")
    )


@pytest.mark.parametrize("invalid", ["bad_context", "outside", "wrong_header", "empty"])
def test_legacy_preflights_every_section_and_never_writes_outside(
    tmp_path: Path, invalid: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    first, second = _files(root)
    outside = tmp_path / "outside"
    outside.write_bytes(b"b old\n")
    original = FileSnapshot.read(first)
    block = _legacy()
    if invalid == "bad_context":
        block = block.replace("-b old", "-missing")
    elif invalid == "outside":
        block = block.replace("b.txt", "../outside")
    elif invalid == "wrong_header":
        block = block.replace("+++ b/b.txt", "+++ b/../outside")
    else:
        block += "bad.txt:\nnot a hunk\n"
    result = MultiEdit(str(root)).apply_multiedit(block, dry_run=False)
    assert not result.success
    assert FileSnapshot.read(first) == original
    assert second.read_bytes() == outside.read_bytes() == b"b old\n"
    _clean(root)


def _plain() -> str:
    return "".join(
        generate_diff_patch(f"{name} old\n", f"{name} new\n", f"{name}.txt")
        for name in ("a", "b")
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_compatibility_path_uses_guarded_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    first, second = _files(tmp_path)
    replace = os.replace

    def fail_second(source: Path, destination: Path) -> None:
        if destination == second:
            assert first.read_bytes() == b"a new\r\n"
            raise OSError("injected replacement failure")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_second)
    if legacy:
        result = MultiEdit(str(tmp_path)).apply_multiedit(_legacy(), dry_run=False)
        assert not result.success and result.rollback_performed
        assert not result.files_edited
    else:
        text = apply_unified_patch(_plain(), workspace_path=str(tmp_path))
        assert "injected replacement failure" in text
    assert first.read_bytes() == b"a old\r\n" and second.read_bytes() == b"b old\n"
    _clean(tmp_path)


@pytest.mark.parametrize("entry", ["single", "unified", "legacy"])
def test_compat_preimage_is_taken_before_the_first_hunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    first, second = _files(tmp_path)
    commit = EditService._commit_text_changes

    def replace_input(instance: EditService, *args: Any, **kwargs: Any) -> Any:
        first.write_bytes(b"user version\n")
        return commit(instance, *args, **kwargs)

    monkeypatch.setattr(EditService, "_commit_text_changes", replace_input)
    if entry == "single":
        patch = generate_diff_patch("a old\n", "a new\n", "a.txt")
        assert "Read it again" in apply_diff_to_file(str(first), patch)
    elif entry == "unified":
        assert "Read it again" in apply_unified_patch(
            _plain(), workspace_path=str(tmp_path)
        )
    else:
        result = MultiEdit(str(tmp_path)).apply_multiedit(_legacy(), dry_run=False)
        assert not result.success and not result.rollback_performed
    assert first.read_bytes() == b"user version\n"
    assert second.read_bytes() == b"b old\n"
    _clean(tmp_path)


def test_repeated_section_commits_one_final_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = _files(tmp_path)
    replace = os.replace
    published = []

    def observe(source: Path, destination: Path) -> None:
        published.append(source.read_bytes())
        replace(source, destination)

    monkeypatch.setattr(os, "replace", observe)
    block = "a.txt:\n" + generate_diff_patch("a old\n", "temp\n", "a.txt")
    block += "a.txt:\n" + generate_diff_patch("temp\n", "done\n", "a.txt")
    result = MultiEdit(str(tmp_path)).apply_multiedit(block, dry_run=False)
    assert result.success and result.files_edited == [str(first)]
    assert published == [b"done\r\n"]


def test_new_files_and_deletions_handle_empty_ranges(tmp_path: Path) -> None:
    first, second = _files(tmp_path)
    patch = (
        "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+new\n+contents\n"
        "--- a/a.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-a old\n"
        "--- a/b.txt\n+++ b/b.txt\n@@ -0,0 +1 @@\n+start\n"
    )
    result = json.loads(apply_unified_patch(patch, str(tmp_path), return_json=True))
    added = tmp_path / "new.txt"
    assert result["status"] == "success" and result["created"] == [str(added)]
    assert added.read_bytes() == b"new\ncontents\n"
    assert not first.exists() and second.read_bytes() == b"start\nb old\n"
    _clean(tmp_path)


@pytest.mark.parametrize(
    "original,updated", [("old", "new"), ("before\n", "after"), ("x", "y\n")]
)
def test_final_newline_survives_a_unified_roundtrip(
    tmp_path: Path, original: str, updated: str
) -> None:
    target = tmp_path / "notes.txt"
    target.write_bytes(original.encode())
    patch = generate_diff_patch(original, updated, "notes.txt")
    result = apply_diff_to_file(str(target), patch, return_json=True)
    assert json.loads(result)["status"] == "success"
    assert target.read_bytes() == updated.encode()


def test_bad_lengths_and_ambiguous_offsets_fail_before_any_write(
    tmp_path: Path,
) -> None:
    first, second = _files(tmp_path)
    second.write_bytes(b"same\nsame\n")
    original = FileSnapshot.read(first)
    for hunk in ("@@ -1 +1 @@\n-same\n+one\n+two\n", "@@ -9 +9 @@\n-same\n+two\n"):
        patch = generate_diff_patch("a old\n", "a new\n", "a.txt")
        patch += "--- a/b.txt\n+++ b/b.txt\n" + hunk
        error = apply_unified_patch(patch, workspace_path=str(tmp_path))
        assert error.startswith("Error applying diff")
        assert FileSnapshot.read(first) == original
        assert second.read_bytes() == b"same\nsame\n"
        assert not (tmp_path / "errors_log").exists()
    _clean(tmp_path)
