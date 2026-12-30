"""Prepare and reconcile one task's draft PR across restarts."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from penguin.system.atomic_storage import (
    atomic_write_text,
    interprocess_lock,
    store_lock,
)

from .contribution_git import ContributionError

if TYPE_CHECKING:
    from pathlib import Path

    from .contribution_remote import DraftReceipt, GitHubRemote

__all__ = ["UnknownOutcome", "hosted_branch", "publish_task", "task_branch"]


class UnknownOutcome(ContributionError):
    """Remote effects need reconciliation before further publication."""


def _digest(*parts: Any) -> str:
    data = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def hosted_branch(contribution_id: str) -> str:
    """Use one server-selected feature branch for the life of a contribution."""
    if not contribution_id:
        raise ContributionError("Missing contribution ID")
    return "penguin/task-" + _digest("hosted", contribution_id)[:24]


def task_branch(task: Any, contribution_id: str = "") -> str:
    """Keep retry identity stable across restarts, title edits and clock changes."""
    if not task.id:
        raise ContributionError("Task ID is required for publication")
    # A hosted ID owns a single destination, even if a caller changes the task
    # or tool kind. The persisted identity rejects changed intent on retry.
    if contribution_id:
        return hosted_branch(contribution_id)
    identifier = _digest("task", getattr(task, "project_id", ""), task.id)
    return f"penguin/task-{identifier[:24]}"


@dataclass
class _Record:
    identity: str
    repository_id: int
    base: str
    parent: str
    tree: str
    stage: str = "prepared"
    commit: str = ""
    number: int | None = None

    def save(self, path: Path, stage: str) -> None:
        self.stage = stage
        atomic_write_text(path, json.dumps(asdict(self), sort_keys=True))

    @classmethod
    def load(cls, path: Path) -> _Record | None:
        if path.is_symlink():
            raise ContributionError("Unsafe contribution receipt path")
        if not path.exists():
            return None
        try:
            record = cls(**json.loads(path.read_text(encoding="utf-8")))
            if record.stage not in {
                "prepared",
                "committed",
                "pushing",
                "pushed",
                "opening",
                "recorded",
            } or not all(
                re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value)
                for value in (record.parent, record.tree)
            ):
                raise ValueError("invalid fields")
            return record
        except (TypeError, ValueError) as exc:
            raise ContributionError(
                "The contribution receipt needs inspection"
            ) from exc


def _matches(
    remote: GitHubRemote, branch: str, record: _Record, pr: DraftReceipt
) -> bool:
    return (
        pr.repository_id == remote.target.repository_id
        and pr.head == branch
        and pr.sha == record.commit
        and pr.base == remote.target.base
        and type(pr.number) is int
        and pr.number > 0
        and record.number in (None, pr.number)
        and pr.url.lower()
        == f"https://github.com/{remote.checkout.name}/pull/{pr.number}"
    )


def _publish(
    remote: GitHubRemote, task: Any, validation: dict[str, Any], path: Path, branch: str
) -> dict[str, Any]:
    target = remote.target
    if validation.get("expected_base") not in (None, target.base):
        raise ContributionError("Authorized base differs from the selected branch")
    checkout = remote.checkout
    grant = remote.binding.grant if remote.binding else None
    paths = validation.get("changed_files")
    if paths is not None and (
        not isinstance(paths, (list, tuple))
        or not all(isinstance(p, str) for p in paths)
    ):
        raise ContributionError("Expected a list of verified file paths")
    if grant:
        if paths is not None and sorted(paths) != sorted(grant.paths):
            raise ContributionError("Changed files do not match the execution grant")
        paths = grant.paths
    identity = _digest(
        target.repository_id,
        checkout.name,
        branch,
        task.id,
        task.title,
        task.description,
        sorted(paths) if paths is not None else None,
    )
    record = _Record.load(path)
    if record is None:
        if checkout.git("rev-parse", "HEAD") != target.base_sha:
            raise ContributionError(
                "The checkout must start at the authorized base commit"
            )
        changed = checkout.changed_files()
        if not changed:
            return {"status": "no_changes", "message": "No candidate changes found"}
        if not paths:
            raise ContributionError(
                "Supply the verified changed_files before publication"
            )
        remote.require("commit")
        tree = checkout.prepare_tree(target.base_sha, paths)
        record = _Record(
            identity, target.repository_id, target.base, target.base_sha, tree
        )
        record.save(path, "prepared")
    if (
        record.identity != identity
        or record.repository_id != target.repository_id
        or record.base != target.base
        or target.base == branch
        or (grant and record.parent != target.base_sha)
    ):
        raise ContributionError(
            "Contribution identity changed. Inspect the existing receipt"
        )
    if not paths:
        raise ContributionError("Missing the prepared file list")
    checkout.verify_tree(record.parent, record.tree, paths)
    title = " ".join(task.title.split())[:200]
    message = f"feat(task): {title}\n\nPenguin-Contribution: {identity}"
    remote.require("commit" if record.stage == "prepared" else "inspect")
    if record.stage != "prepared" and (
        not record.commit
        or checkout.git("rev-parse", "--verify", f"refs/heads/{branch}")
        != record.commit
    ):
        raise ContributionError("The prepared branch no longer matches its receipt")
    commit = checkout.prepared_commit(
        branch=branch,
        parent=record.parent,
        tree=record.tree,
        message=message,
    )
    if record.stage == "prepared":
        record.commit = commit
        record.save(path, "committed")

    # Re-read both remote resources before any repeat. An unsuccessful lookup
    # must not be treated as an absent branch or a missing pull request.
    try:
        tip = remote.branch_tip(branch)
        pr = remote.lookup(branch)
    except Exception as exc:
        raise UnknownOutcome(
            "Remote branch or PR lookup failed. Retry reconciliation"
        ) from exc
    created = False
    if pr is None:
        if record.stage in {"opening", "recorded"}:
            raise UnknownOutcome("PR outcome is unknown. Inspect the existing branch")
        if target.base_sha != record.parent:
            raise ContributionError("The authorized base moved before publication")
        if tip is None:
            if record.stage in {"pushing", "pushed"}:
                raise UnknownOutcome("Push outcome is unknown. Inspect the remote ref")
            remote.require("push")
            record.save(path, "pushing")
            try:
                remote.push_new(branch, record.commit)
                tip = remote.branch_tip(branch)
            except Exception as exc:
                raise UnknownOutcome(
                    "Push is unconfirmed. Reconcile the remote ref"
                ) from exc
        if tip != record.commit:
            raise ContributionError("Remote head differs from the prepared commit")
        record.save(path, "pushed")
        # Persist intent before invoking the API. A lost response is reconciled
        # by lookup on the next attempt, never by a blind second create.
        remote.require("draft")
        record.save(path, "opening")
        body = (
            f"{task.description[:40000]}\n\n"
            f"Task ID: {task.id}\n\nCommit: {record.commit}\n\n"
            f"<!-- penguin-contribution:{identity} -->"
        )
        try:
            remote.create_draft(branch, record.commit, title, body)
            pr = remote.lookup(branch)
        except Exception as exc:
            raise UnknownOutcome(
                "PR creation is unconfirmed. Reconcile the existing branch"
            ) from exc
        created = True
    if tip != record.commit or pr is None or not _matches(remote, branch, record, pr):
        raise UnknownOutcome("PR identity is unconfirmed. Inspect the remote branch")
    record.number = pr.number
    record.save(path, "recorded")
    return {
        "status": "created" if created else "already_exists",
        "message": "Verified draft publication" if created else "Verified existing PR",
        "pr_url": pr.url,
        "pr_number": pr.number,
        "repository": checkout.name,
        "branch": branch,
        "base": record.base,
        "commit_sha": record.commit,
        "contribution_id": grant.contribution_id if grant else identity,
    }


def publish_task(
    remote: GitHubRemote, task: Any, validation: dict[str, Any]
) -> dict[str, Any]:
    """Serialize one delivery across threads and processes sharing the checkout."""
    if validation.get("validated") is not True:
        return {"status": "validation_failed", "message": "Validation did not pass"}
    grant = remote.binding.grant if remote.binding else None
    branch = task_branch(task, grant.contribution_id if grant else "")
    path, lock = _receipt_paths(remote, _digest(branch))
    with store_lock(path), interprocess_lock(lock):
        return _publish(remote, task, validation, path, branch)


def _receipt_paths(remote: GitHubRemote, key: str) -> tuple[Path, Path]:
    """Keep publication and update intents outside the worktree."""
    directory = remote.checkout.git_dir / "penguin-contributions"
    if directory.is_symlink() or directory.resolve().parent != remote.checkout.git_dir:
        raise ContributionError("Unsafe contribution store")
    directory.mkdir(exist_ok=True, mode=0o700)
    path = directory / f"{key}.json"
    lock = path.with_suffix(".lock")
    if lock.is_symlink() or path.is_symlink():
        raise ContributionError("Unsafe contribution lock or receipt")
    return path, lock
