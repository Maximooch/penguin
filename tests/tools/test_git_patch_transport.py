"""Optional patch backends act only on disposable local Git checkouts."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from penguin.tools.core.support import apply_unified_patch, generate_diff_patch
from penguin.tools.editing import git_patch
from penguin.tools.multiedit import MultiEdit


def _run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if not shutil.which("git"):
        pytest.skip("These integration tests require a local Git installation")
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "PENGUIN_PATCH_THREEWAY",
        "PENGUIN_PATCH_SHADOW",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    monkeypatch.setenv("PENGUIN_PATCH_ROBUST", "1")
    monkeypatch.setenv("PENGUIN_PATCH_BRANCH", "penguin-test-shadow")
    _run(tmp_path, "init", "-q")
    for name, value in (
        ("user.name", "Test"),
        ("user.email", "test@example.test"),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ):
        _run(tmp_path, "config", name, value)
    (tmp_path / "a.txt").write_bytes(b"one\n")
    _run(tmp_path, "add", "a.txt")
    _run(tmp_path, "commit", "-qm", "base")
    (tmp_path / "keep.txt").write_bytes(b"keep staged\n")
    _run(tmp_path, "add", "keep.txt")
    return tmp_path


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    log = []
    original = git_patch._git

    def run(root: Path, *args: str, **kwargs: Any) -> Any:
        assert args[0] not in {"push", "pull", "fetch", "clone", "remote", "ls-remote"}
        log.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(git_patch, "_git", run)
    return log


def _patch(old: str = "one", new: str = "two") -> str:
    return generate_diff_patch(old + "\n", new + "\n", "a.txt")


def _apply(root: Path, patch: str) -> dict[str, Any]:
    return json.loads(
        apply_unified_patch(patch, workspace_path=str(root), return_json=True)
    )


@pytest.mark.parametrize("compat", [False, True])
def test_success_returns_after_one_git_apply_and_preserves_the_index(
    repo: Path, calls: list[tuple[str, ...]], compat: bool
) -> None:
    staged = _run(repo, "diff", "--cached")
    if compat:
        result = MultiEdit(str(repo)).apply_multiedit("a.txt:\n" + _patch(), False)
        assert result.success, result.error_messages
    else:
        assert _apply(repo, _patch())["status"] == "success"
    assert (repo / "a.txt").read_bytes() == b"two\n"
    assert _run(repo, "diff", "--cached") == staged
    assert [args for args in calls if args[0] == "apply"] == [
        ("apply", "--check", "-"),
        ("apply", "-"),
    ]


def test_shadow_is_local_reusable_and_never_stages_unrelated_work(
    repo: Path, calls: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_PATCH_SHADOW", "1")
    staged = _run(repo, "diff", "--cached")
    result = _apply(repo, _patch())
    assert result["status"] == "success" and result["commit"]
    shadow = Path(result["worktree"])
    assert shadow.is_relative_to(repo)
    assert (shadow / "a.txt").read_bytes() == b"two\n"
    second = _apply(repo, _patch("two", "three"))
    assert second["status"] == "success" and second["commit"] != result["commit"]
    assert (shadow / "a.txt").read_bytes() == b"three\n"
    assert (repo / "a.txt").read_bytes() == b"one\n"
    assert _run(repo, "diff", "--cached") == staged
    assert _run(shadow, "status", "--porcelain") == ""
    assert [cmd for cmd in calls if cmd[0] == "add"] == [("add", "--", "a.txt")] * 2

    (shadow / "private.txt").write_bytes(b"user")
    _run(shadow, "add", "private.txt")
    shadow_index = _run(shadow, "diff", "--cached")
    refused = apply_unified_patch(_patch(), workspace_path=str(repo))
    assert "uncommitted" in refused
    assert _run(shadow, "diff", "--cached") == shadow_index
    assert _run(repo, "diff", "--cached") == staged
    assert (repo / "a.txt").read_bytes() == b"one\n"


def test_shadow_never_falls_back_to_the_live_tree(
    repo: Path, calls: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_PATCH_SHADOW", "true")
    (repo / ".penguin_shadow_worktree").mkdir()
    result = apply_unified_patch(_patch(), workspace_path=str(repo))
    assert result.startswith("Error applying diff") and "linked checkout" in result
    assert not any(cmd[0] == "apply" for cmd in calls)
    assert (repo / "a.txt").read_bytes() == b"one\n"


def test_git_conflict_reports_the_actual_unmerged_file(
    repo: Path, calls: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_PATCH_THREEWAY", "1")
    target = repo / "a.txt"
    target.write_bytes(b"incoming\n")
    patch = _run(repo, "diff", "--", "a.txt") + "\n"
    target.write_bytes(b"current\n")
    _run(repo, "commit", "--only", "-qm", "local change", "--", "a.txt")
    before = _run(repo, "show", ":keep.txt")
    result = _apply(repo, patch)
    assert result["status"] == "conflict" and result["conflicted"] == ["a.txt"]
    assert "<<<<<<<" in target.read_text() and ">>>>>>>" in target.read_text()
    assert _run(repo, "show", ":keep.txt") == before
    assert calls.count(("apply", "--3way", "-")) == 1


def test_exception_after_git_dispatch_cannot_start_an_internal_retry(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = git_patch._git
    attempted = []

    def fail(root: Path, *args: str, **kwargs: Any) -> Any:
        if args == ("apply", "-"):
            attempted.append(args)
            raise OSError("injected command failure")
        return original(root, *args, **kwargs)

    monkeypatch.setattr(git_patch, "_git", fail)
    result = apply_unified_patch(_patch(), workspace_path=str(repo))
    assert "injected command failure" in result
    assert len(attempted) == 1
    assert (repo / "a.txt").read_bytes() == b"one\n"


def test_git_revalidates_after_check_without_overwriting_a_concurrent_edit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = git_patch._git

    def race(root: Path, *args: str, **kwargs: Any) -> Any:
        assert args != ("apply", "-")
        value = original(root, *args, **kwargs)
        if args == ("apply", "--check", "-"):
            (repo / "a.txt").write_bytes(b"new user edit\n")
        return value

    monkeypatch.setattr(git_patch, "_git", race)
    error = _apply(repo, _patch())
    assert error["status"] == "error" and "Read it again" in error["error"]
    assert (repo / "a.txt").read_bytes() == b"new user edit\n"


def test_shadow_outside_git_never_rewrites_ordinary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_PATCH_SHADOW", "yes")
    (tmp_path / "a.txt").write_bytes(b"one\n")
    result = _apply(tmp_path, _patch())
    assert result["status"] == "error"
    assert (tmp_path / "a.txt").read_bytes() == b"one\n"


def test_shadow_checkpoint_does_not_invoke_hooks_or_inherit_git_overrides(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_PATCH_SHADOW", "true")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.bare")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    assert _apply(repo, _patch())["status"] == "success"
    assert (repo / "a.txt").read_bytes() == b"one\n"


@pytest.mark.parametrize("driver", ["filter.fixture.clean", "merge.fixture.driver"])
def test_git_drivers_require_review_before_checkout_or_write(
    repo: Path, calls: list[tuple[str, ...]], driver: str
) -> None:
    _run(repo, "config", driver, "fixture")
    result = _apply(repo, _patch())
    assert result["status"] == "error" and "requires review" in result["error"]
    assert not any(cmd[0] in {"apply", "switch", "worktree"} for cmd in calls)


def test_git_patch_in_nested_root_does_not_silently_skip_paths(repo: Path) -> None:
    nested = repo / "subfolder"
    nested.mkdir()
    (nested / "a.txt").write_bytes(b"one\n")
    assert _apply(nested, _patch())["status"] == "error"
    assert (nested / "a.txt").read_bytes() == (repo / "a.txt").read_bytes() == b"one\n"
