"""Offline hosted publication against a real checkout and a disposable bare remote."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.project.contribution_git import (
    CheckedOutRepository,
    ContributionError,
    github_repository,
)
from penguin.project.contribution_remote import (
    bind_contribution,
)
from penguin.project.git_manager import GitManager
from penguin.system.execution_context import execution_context_scope
from tests.contribution_fixtures import SLUG, TASK, VALIDATED, _git, make_repo

if TYPE_CHECKING:
    from pathlib import Path
    from types import SimpleNamespace


@pytest.fixture
def setup_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return make_repo(tmp_path, monkeypatch)


async def _publish(
    repo: SimpleNamespace, validation: dict[str, Any] = VALIDATED
) -> dict[str, Any]:
    with execution_context_scope(repo.ctx), bind_contribution(repo.grant, repo.broker):
        manager = GitManager(repo.root, repo_owner_and_name=SLUG)
        return await manager.create_pr_for_task(TASK, validation)


@pytest.mark.parametrize("fault", ["", "push", "draft", "inspect"])
@pytest.mark.asyncio
async def test_lost_ack_reconciles_from_clean_checkout(
    setup_repo: SimpleNamespace, fault: str
) -> None:
    r = setup_repo
    _git(r.root, "add", "note.txt")
    initial_index = _git(r.root, "write-tree")
    r.broker.fault = fault
    result = await _publish(r)
    assert result["status"] == ("outcome_unknown" if fault else "created"), result
    assert "fake token" not in str(result)
    assert _git(r.root, "write-tree") == initial_index
    assert _git(r.root, "branch", "--show-current") == "trunk"
    _git(r.root, "restore", "--source=HEAD", "--staged", "--worktree", "--", "note.txt")
    r.broker.fault = ""
    result = await _publish(r)
    assert result["status"] in {"created", "already_exists"}, result
    assert result["base"] == "trunk"
    assert result["pr_number"] == 88
    assert result["contribution_id"] == r.grant.contribution_id
    assert _git(r.bare, "rev-parse", result["branch"]) == result["commit_sha"]
    assert _git(r.bare, "rev-parse", "trunk") == r.grant.target.base_sha
    assert _git(r.bare, "show", result["branch"] + ":note.txt") == "new"
    assert (await _publish(r))["status"] == "already_exists"
    assert r.broker.effects == ["push", "draft"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["opening", "push_before", "revoke"])
async def test_ambiguous_and_revoked_operations_do_not_repeat(
    setup_repo: SimpleNamespace, fault: str
) -> None:
    r = setup_repo
    r.broker.fault = fault
    assert (await _publish(r))["status"] == "outcome_unknown"
    r.broker.fault = ""
    if fault == "revoke":
        with pytest.raises(ContributionError):
            await _publish(r)
    else:
        assert (await _publish(r))["status"] == "outcome_unknown"
    assert r.broker.effects == (["push", "draft"] if fault == "opening" else ["push"])


@pytest.mark.asyncio
async def test_dirty_unrelated_files_and_partial_staging_are_rejected(
    setup_repo: SimpleNamespace,
) -> None:
    r = setup_repo
    (r.root / "else.txt").write_text("unrelated")
    assert (await _publish(r))["status"] == "error"
    (r.root / "else.txt").unlink()
    _git(r.root, "add", "note.txt")
    (r.root / "note.txt").write_text("mixed")
    assert (await _publish(r))["status"] == "error"
    assert not r.broker.effects


@pytest.mark.asyncio
async def test_rename_deletion_and_new_file_are_bound_to_grant(
    setup_repo: SimpleNamespace,
) -> None:
    r = setup_repo
    (r.root / "note.txt").unlink()
    _git(r.root, "mv", "old.txt", "renamed.txt")
    (r.root / "untracked.txt").write_text("new")
    paths = ("old.txt", "renamed.txt", "note.txt", "untracked.txt")
    r.broker.grant = r.grant = replace(r.grant, paths=paths)
    result = await _publish(r, {"validated": True, "changed_files": list(paths)})
    assert result["status"] == "created", result
    assert _git(
        r.bare, "ls-tree", "-r", "--name-only", result["commit_sha"]
    ).splitlines() == ["renamed.txt", "untracked.txt"]


@pytest.mark.parametrize(
    "name", ["session_id", "agent_id", "request_id", "workspace_root", "project_root"]
)
@pytest.mark.asyncio
async def test_grant_is_not_transferable(
    setup_repo: SimpleNamespace, name: str
) -> None:
    r = setup_repo
    r.ctx = replace(r.ctx, **{name: "unrelated"})
    with pytest.raises(ContributionError):
        await _publish(r)
    assert not r.broker.effects


@pytest.mark.asyncio
async def test_hosted_execution_cannot_fall_back_to_local_credentials(
    setup_repo: SimpleNamespace,
) -> None:
    r = setup_repo
    manager = GitManager(r.root, repo_owner_and_name=SLUG)
    with execution_context_scope(r.ctx):
        assert (await manager.create_pr_for_task(TASK, VALIDATED))["status"] == "error"
    r.broker.grant = r.grant = replace(r.grant, expires_at=time.time() - 1)
    with pytest.raises(ContributionError):
        await _publish(r)
    assert not r.broker.effects


@pytest.mark.asyncio
async def test_cancelled_lookup_cannot_start_a_push(
    setup_repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = setup_repo
    entered, finish, done = threading.Event(), threading.Event(), threading.Event()

    def delayed(*args: Any) -> None:
        entered.set()
        assert finish.wait(10)

    original = GitManager._publish

    def observed(*args: Any) -> dict[str, Any]:
        try:
            return original(*args)
        finally:
            done.set()

    monkeypatch.setattr(r.broker, "lookup", delayed)
    monkeypatch.setattr(GitManager, "_publish", observed)
    task = asyncio.create_task(_publish(r))
    assert await asyncio.to_thread(entered.wait, 15)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        finish.set()
    assert await asyncio.to_thread(done.wait, 8)
    assert not r.broker.effects


@pytest.mark.asyncio
async def test_forged_receipt_cannot_expand_files(setup_repo: SimpleNamespace) -> None:
    r = setup_repo
    r.broker.fault = "inspect"
    assert (await _publish(r))["status"] == "outcome_unknown"
    receipt = next((r.root / ".git/penguin-contributions").glob("*.json"))
    record = json.loads(receipt.read_text())
    (r.root / "old.txt").write_text("unauthorized")
    _git(r.root, "add", "old.txt", "note.txt")
    record.update(stage="prepared", tree=_git(r.root, "write-tree"), commit="")
    receipt.write_text(json.dumps(record))
    r.broker.fault = ""
    assert "Staged contribution" in (await _publish(r))["message"]
    assert not r.broker.effects


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com.evil.invalid/example/fixture",
        "https://fake@github.com/example/fixture",
        "https://github.com/example/fixture?secret=hidden",
        "https://github.com/example/fixture/other",
        "file:///example/fixture",
        "git@github.com:example/..",
    ],
)
def test_remote_identity_is_exact(url: str) -> None:
    with pytest.raises(ContributionError):
        github_repository(url)


def test_extra_or_wrong_push_url_is_rejected(setup_repo: SimpleNamespace) -> None:
    r = setup_repo
    _git(
        r.root,
        "remote",
        "set-url",
        "--push",
        "origin",
        "https://github.com/example/other",
    )
    with pytest.raises(ContributionError):
        CheckedOutRepository(r.root, SLUG)


@pytest.mark.asyncio
async def test_two_callers_publish_once(setup_repo: SimpleNamespace) -> None:
    r = setup_repo
    first, second = await asyncio.gather(_publish(r), _publish(r))
    assert {first["status"], second["status"]} == {"already_exists", "created"}
    assert first["commit_sha"] == second["commit_sha"]
    assert r.broker.effects == ["push", "draft"]


@pytest.mark.asyncio
async def test_crash_after_local_commit_reuses_branch(
    setup_repo: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.project.contribution import _Record

    r = setup_repo
    save = _Record.save

    def crashing(record: _Record, path: Path, stage: str) -> None:
        if stage == "committed":
            raise OSError("simulated loss of receipt write")
        save(record, path, stage)

    with monkeypatch.context() as patch:
        patch.setattr(_Record, "save", crashing)
        assert (await _publish(r))["status"] == "error"
    assert not r.broker.effects
    sha = _git(r.root, "for-each-ref", "--format=%(objectname)", "refs/heads/penguin")
    result = await _publish(r)
    assert result["status"] == "created" and result["commit_sha"] == sha
    assert r.broker.effects == ["push", "draft"]


@pytest.mark.asyncio
async def test_wrong_head_cannot_be_accepted(setup_repo: SimpleNamespace) -> None:
    r = setup_repo
    await _publish(r)
    r.broker.pr = replace(r.broker.pr, sha="0" * 40)
    result = await _publish(r)
    assert result["status"] == "outcome_unknown" and "pr_url" not in result
    assert r.broker.effects == ["push", "draft"]


@pytest.mark.asyncio
async def test_stopped_grant_cannot_leak_through_copied_context(
    setup_repo: SimpleNamespace,
) -> None:
    r = setup_repo
    resume = asyncio.Event()

    async def deferred() -> dict[str, Any]:
        await resume.wait()
        return await GitManager(r.root, repo_owner_and_name=SLUG).create_pr_for_task(
            TASK, VALIDATED
        )

    with execution_context_scope(r.ctx), bind_contribution(r.grant, r.broker):
        pending = asyncio.create_task(deferred())
    resume.set()
    assert (await pending)["status"] == "error"
    assert not r.broker.effects


@pytest.mark.asyncio
async def test_hosted_filter_rejected_before_status(
    setup_repo: SimpleNamespace,
) -> None:
    r = setup_repo
    _git(r.root, "config", "filter.fixture.clean", "false")
    result = await _publish(r)
    assert result["status"] == "error" and "filters" in result["message"]
    assert not r.broker.effects


def test_live_receipt_requires_a_repository_action() -> None:
    from tests.live_contribution import task_receipt

    with pytest.raises(pytest.fail.Exception):
        task_receipt({"response": "Created https://github.com/example/fixture/pull/1"})
    receipt = {"status": "created", "commit_sha": "a" * 40}
    payload = {
        "action_results": [
            {"action": "create_improvement_pr", "result": json.dumps(receipt)}
        ]
    }
    assert task_receipt(payload) == receipt
