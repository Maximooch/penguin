"""Integration with real Git in disposable, per-test repositories."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from penguin.environments import (
    EnvironmentConflict,
    EnvironmentFailure,
    EnvironmentManager,
)
from penguin.environments.models import EnvironmentStatus as State

if TYPE_CHECKING:
    from collections.abc import Callable


def test_dirty_source_and_entire_index_survive_a_reviewable_handoff(
    manager: EnvironmentManager,
    repository: Path,
    git: Callable[..., bytes],
) -> None:
    (repository / "main.py").write_bytes(b"unrelated local changes\n")
    (repository / "personal.txt").write_text("private")
    git(repository, "add", "--", "main.py")
    before = git(repository, "status", "--porcelain")
    index = (repository / ".git" / "index").read_bytes()
    initial_refs = git(repository, "show-ref")
    record = manager.create(repository, provider="worktree")
    directory = Path(record.directory)
    assert record.source_dirty and record.base_commit
    assert (directory / "main.py").read_bytes() == b"base\n"
    assert not (directory / "personal.txt").exists()
    assert not (directory / ".git").is_dir()
    with manager.execution(record.environment_id, "run_first"):
        (directory / "main.py").write_text("isolated edits")
        (directory / "new.txt").write_text("new")
        (directory / "ignored.txt").write_text("ignored content")
    review = manager.handoff(record.environment_id)
    assert review["review"] == {
        "clean": False,
        "inspected": True,
        "detached": True,
        "head_changed": False,
        "tracked": 1,
        "untracked": 1,
        "ignored": 1,
    }
    assert review["paths"] == [
        {"path": "main.py", "kind": "tracked"},
        {"path": "new.txt", "kind": "untracked"},
    ]
    assert "ignored.txt" not in str(review)
    assert git(repository, "show-ref") == initial_refs
    assert (repository / ".git" / "index").read_bytes() == index
    assert git(repository, "status", "--porcelain") == before
    assert (repository / "main.py").read_bytes() == b"unrelated local changes\n"
    assert (repository / "personal.txt").read_text() == "private"
    stopped = manager.stop(record.environment_id)
    assert stopped.status is State.STOPPED
    with pytest.raises(EnvironmentConflict):
        manager.stop(record.environment_id, remove=True)
    assert (directory / "main.py").read_text() == "isolated edits"


@pytest.mark.parametrize(
    "change",
    ["tracked", "untracked", "ignored", "staged", "committed", "branch", "hidden"],
)
def test_cleanup_refuses_every_kind_of_unreviewed_content(
    manager: EnvironmentManager,
    repository: Path,
    git: Callable[..., bytes],
    change: str,
) -> None:
    record = manager.create(repository, provider="worktree")
    directory = Path(record.directory)
    if change == "branch":
        git(directory, "checkout", "-qb", "user-branch")
    else:
        if change == "hidden":
            git(directory, "update-index", "--assume-unchanged", "main.py")
        file = directory / {"untracked": "new.txt", "ignored": "ignored.txt"}.get(
            change, "main.py"
        )
        file.write_text("keep me")
        if change in {"staged", "committed"}:
            git(directory, "add", "--", "main.py")
            if change == "committed":
                git(directory, "commit", "-qm", "Keep my commit")
    with pytest.raises(EnvironmentConflict):
        manager.stop(record.environment_id, remove=True)
    assert directory.is_dir()
    if change != "branch":
        assert file.read_text() == "keep me"
    assert (repository / "main.py").read_bytes() == b"base\n"


def test_clean_removal_is_explicit_and_idempotent(
    manager: EnvironmentManager,
    repository: Path,
    git: Callable[..., bytes],
) -> None:
    original = git(repository, "worktree", "list", "--porcelain")
    record = manager.create(repository, provider="worktree")
    directory = Path(record.directory)
    assert manager.stop(record.environment_id).removed is False
    assert directory.is_dir()
    removed = manager.stop(record.environment_id, remove=True)
    assert removed.status is State.STOPPED and removed.removed
    assert not directory.exists()
    assert manager.stop(record.environment_id, remove=True) == removed
    assert git(repository, "worktree", "list", "--porcelain") == original


@pytest.mark.parametrize("replacement", ["marker", "checkout", "registration"])
def test_replaced_checkout_never_gains_access_or_cleanup(
    manager: EnvironmentManager, repository: Path, replacement: str
) -> None:
    record = manager.create(repository, provider="worktree")
    directory = Path(record.directory)
    marker = directory / ".git"
    if replacement == "marker":
        marker.rename(directory / "previous-marker")
        marker.write_text(f"gitdir: {repository / '.git'}")
    elif replacement == "registration":
        registration = repository / ".git" / "worktrees" / record.environment_id
        (registration / "gitdir").write_text(str(repository / ".git"))
    else:
        directory.rename(directory.with_name("preserved"))
        directory.mkdir()
        (directory / "private").write_text("keep")
    with (
        pytest.raises(EnvironmentFailure),
        manager.execution(record.environment_id, "run_replaced"),
    ):
        pytest.fail("No run may start")
    assert manager.store.get(record.environment_id).status is State.STALE
    with pytest.raises(EnvironmentFailure):
        manager.stop(record.environment_id, remove=True)
    assert directory.is_dir()
    assert (repository / "main.py").read_bytes() == b"base\n"


def test_managed_git_rejects_external_filters_retains_failed_provisioning(
    manager: EnvironmentManager,
    repository: Path,
    git: Callable[..., bytes],
) -> None:
    git(repository, "config", "--local", "filter.unknown.smudge", "must-not-run")
    with pytest.raises(EnvironmentFailure):
        manager.create(repository, provider="worktree")
    [record] = manager.store.list()
    assert record.status is State.FAILED
    assert record.reason == "provision_failed"
    assert not Path(record.directory).exists()


def test_git_uses_explicit_cwd_no_shell_or_inherited_credentials(
    manager: EnvironmentManager,
    repository: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    monkeypatch.setenv("GIT_DIR", "foreign")
    monkeypatch.setenv("GIT_ASKPASS", "untrusted")
    monkeypatch.setenv("PENGUIN_API_KEY", "credential")
    monkeypatch.setenv("PROVIDER_TOKEN", "credential")
    original = subprocess.run

    def capture(argv: list[str], **kwargs: Any) -> Any:
        calls.append((argv, kwargs))
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", capture)
    record = manager.create(repository, provider="worktree")
    assert record.status is State.READY and calls
    for args, options in calls:
        assert not options.get("shell")
        assert "credential" not in options["env"].values()
        assert "GIT_DIR" not in options["env"] and "GIT_ASKPASS" not in options["env"]
        assert options["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
        assert any(arg.startswith("core.hooksPath=") for arg in args)
        assert options["cwd"] in {Path(record.directory), repository}
    assert not any("--force" in args for args, _ in calls)


def test_borrowed_git_pointer_cannot_modify_another_repository(
    manager: EnvironmentManager,
    repository: Path,
    git: Callable[..., bytes],
) -> None:
    fake = repository.parent / "unrelated"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {(repository / '.git').as_posix()}\n")
    previous = git(repository, "worktree", "list", "--porcelain")
    with pytest.raises(EnvironmentFailure):
        manager.create(fake, provider="worktree")
    assert git(repository, "worktree", "list", "--porcelain") == previous
    assert not list(manager.store.trees.iterdir())
