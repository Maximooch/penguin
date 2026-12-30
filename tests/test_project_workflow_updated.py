"""Repository tools use the execution checkout and a verified draft."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from penguin.project.contribution_git import ContributionError
from penguin.project.contribution_remote import bind_contribution
from penguin.system.execution_context import execution_context_scope
from penguin.tools.repository_tools import (
    commit_and_push_changes,
    create_and_switch_branch,
    create_feature_pr,
    get_repository_status,
)
from tests.contribution_fixtures import _git, make_repo

if TYPE_CHECKING:
    from pathlib import Path


def test_tool_uses_execution_checkout_and_reports_verified_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = make_repo(tmp_path, monkeypatch)
    with execution_context_scope(r.ctx), bind_contribution(r.grant, r.broker):
        status = json.loads(get_repository_status("example", "fixture"))
        assert status["local_path"] == str(r.root)
        assert status["default_branch"] == "trunk"
        assert status["changed_files"] == ["note.txt"]
        for expected in ("created", "already_exists"):
            receipt = json.loads(
                create_feature_pr(
                    "example",
                    "fixture",
                    "greeting",
                    "Add greeting",
                    files_modified="note.txt",
                )
            )
            assert receipt["status"] == expected
            assert receipt["pr_number"] == 88
            assert receipt["commit_sha"] == _git(r.bare, "rev-parse", receipt["branch"])
        assert r.broker.effects == ["push", "draft"]
        with pytest.raises(ContributionError):
            get_repository_status("unrelated", "fixture")
        with pytest.raises(ContributionError):
            create_and_switch_branch("example", "fixture", "other")
        with pytest.raises(ContributionError):
            commit_and_push_changes("example", "fixture", "update", "note.txt")
        assert _git(r.root, "branch", "--show-current") == "trunk"


def test_local_direct_writes_require_feature_branch_and_explicit_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = make_repo(tmp_path, monkeypatch)
    monkeypatch.delenv("PENGUIN_TOOL_ENVIRONMENT")
    with execution_context_scope(r.ctx):
        with pytest.raises(ContributionError, match="feature branch"):
            commit_and_push_changes("example", "fixture", "update", "note.txt")
        create_and_switch_branch("example", "fixture", "develop/example")
        (r.root / "old.txt").write_text("unrelated")
        _git(r.root, "add", "old.txt")
        with pytest.raises(ContributionError, match="verified file list"):
            commit_and_push_changes("example", "fixture", "update", "note.txt")
        assert _git(r.root, "rev-parse", "HEAD") == r.grant.target.base_sha
        assert _git(r.root, "diff", "--cached", "--name-only") == "old.txt"
