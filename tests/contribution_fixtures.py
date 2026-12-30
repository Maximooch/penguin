"""Offline hosted publication against a real checkout and a disposable bare remote."""

from __future__ import annotations

import os
import subprocess
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from penguin.project.contribution_remote import (
    ContributionGrant,
    DraftReceipt,
    RepositoryTarget,
)
from penguin.system.execution_context import ExecutionContext

if TYPE_CHECKING:
    from pathlib import Path

SLUG = "example/fixture"
TASK = SimpleNamespace(
    id="issue-31",
    project_id="demo",
    title="Update fixture",
    description="Verified change",
)
VALIDATED = {"validated": True, "changed_files": ["note.txt"]}


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file"
    )
    return subprocess.check_output(
        ["git", *args],
        cwd=root,
        text=True,
        env=env,
        stderr=subprocess.DEVNULL,
        timeout=15,
    ).strip()


class Broker:
    """Track effects independently of the runtime receipt, including lost acks."""

    def __init__(self, grant: ContributionGrant, bare: Path) -> None:
        self.grant = grant
        self.bare = bare
        self.effects: list[str] = []
        self.pr: DraftReceipt | None = None
        self.fault = ""
        self.revoked = False

    def authorize(self, grant: ContributionGrant, operation: str) -> bool:
        return (
            grant == self.grant
            and not self.revoked
            and operation in {"inspect", "commit", "push", "draft"}
        )

    def branch_tip(self, grant: ContributionGrant, branch: str) -> str | None:
        assert self.authorize(grant, "inspect")
        if self.fault == "inspect":
            raise TimeoutError("fake token must not appear in result")
        return (
            _git(
                self.bare,
                "for-each-ref",
                "--format=%(objectname)",
                "refs/heads/" + branch,
            )
            or None
        )

    def lookup(self, grant: ContributionGrant, branch: str) -> DraftReceipt | None:
        assert self.authorize(grant, "inspect")
        return self.pr

    def push_new(self, grant: ContributionGrant, branch: str, sha: str) -> None:
        assert self.authorize(grant, "push")
        assert branch.startswith("penguin/task-")
        self.effects.append("push")
        if self.fault == "push_before":
            raise TimeoutError
        ref = "refs/heads/" + branch
        _git(
            grant.checkout,
            "push",
            f"--force-with-lease={ref}:",
            str(self.bare),
            f"{sha}:{ref}",
        )
        if self.fault == "revoke":
            self.revoked = True
        if self.fault == "push":
            raise ConnectionError

    def create_draft(
        self, grant: ContributionGrant, branch: str, sha: str, title: str, body: str
    ) -> None:
        assert self.authorize(grant, "draft")
        assert self.branch_tip(grant, branch) == sha
        assert sha in body and title
        self.effects.append("draft")
        if self.fault == "opening":
            raise TimeoutError
        self.pr = DraftReceipt(
            42, branch, sha, "trunk", 88, f"https://github.com/{SLUG}/pull/88"
        )
        if self.fault == "draft":
            raise TimeoutError


def make_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path / "work tree"
    root.mkdir()
    bare = tmp_path / "upstream"
    _git(tmp_path, "init", "--bare", "-b", "trunk", str(bare))
    _git(root, "init", "-b", "trunk")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "remote", "add", "origin", f"https://github.com/{SLUG}.git")
    (root / "note.txt").write_text("start\n")
    (root / "old.txt").write_text("original\n")
    _git(root, "add", "note.txt", "old.txt")
    _git(root, "commit", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "push", str(bare), "refs/heads/trunk:refs/heads/trunk")
    _git(root, "update-ref", "refs/remotes/origin/trunk", base)
    _git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    (root / "note.txt").write_text("new\n")
    (root / ".git/info/exclude").write_text("__pycache__/\n.pytest_cache/\n*.pyc\n")
    ctx = ExecutionContext(
        project_root=str(root),
        directory=str(root),
        workspace_root=str(tmp_path),
        session_id="sess",
        agent_id="agent",
        request_id="run",
        allowed_roots=(str(root),),
    )
    grant = ContributionGrant(
        RepositoryTarget(SLUG, 42, "trunk", base),
        "contribution-12",
        root,
        tmp_path,
        "requester",
        "sess",
        "agent",
        "run",
        ("note.txt",),
        time.time() + 1800,
    )
    monkeypatch.setenv("PENGUIN_TOOL_ENVIRONMENT", "hosted")
    monkeypatch.setattr(
        "penguin.project.git_manager.get_api_key", lambda name: pytest.fail(name)
    )
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(
        root=root, bare=bare, grant=grant, broker=Broker(grant, bare), ctx=ctx
    )
