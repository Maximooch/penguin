"""Broker-authorized review and CI repair of an existing Penguin draft.

The trusted host owns event admission, execution identity, checks on the exact
candidate tree, and the conditional write. No operation accepts a Git remote,
branch, shell command, patch or provider credential from a model.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from penguin.system.atomic_storage import (
    atomic_write_text,
    interprocess_lock,
    store_lock,
)

from .contribution import UnknownOutcome, _digest, _receipt_paths, hosted_branch
from .contribution_git import CheckedOutRepository, ContributionError
from .contribution_remote import (
    DraftReceipt,
    ExecutionBroker,
    GitHubRemote,
    current_contribution,
)

if TYPE_CHECKING:
    from pathlib import Path
    from threading import Event

    from .contribution_remote import ContributionGrant

__all__ = [
    "ContributionFeedback",
    "FeedbackBroker",
    "RepairCheck",
    "RepairReceipt",
    "load_feedback",
    "publish_repair",
]

_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


@dataclass(frozen=True)
class ContributionFeedback:
    """A broker-confirmed immutable event and its original PR revision."""

    event_id: str
    kind: Literal["changes_requested", "check_failed"]
    original: DraftReceipt
    head_repository_id: int
    open: bool
    summary: str


@dataclass(frozen=True)
class RepairCheck:
    """Reference to a check run by the host on the exact staged tree."""

    check_id: str
    tree: str
    passed: bool


@dataclass(frozen=True)
class RepairReceipt:
    """Confirmed remote state, suitable for inclusion in execution evidence."""

    pull: DraftReceipt
    event_id: str
    previous_sha: str
    tree: str
    checks: tuple[str, ...]


@runtime_checkable
class FeedbackBroker(ExecutionBroker, Protocol):
    """Optional host extension. Draft-only brokers have no update authority."""

    def feedback(self, grant: ContributionGrant, event_id: str) -> ContributionFeedback:
        """Verify source, actor, original revision, current PR state and scope."""
        ...

    def checks(
        self, grant: ContributionGrant, event_id: str, tree: str
    ) -> tuple[RepairCheck, ...]:
        """Read the complete set of required check receipts from trusted storage."""
        ...

    def advance(
        self,
        grant: ContributionGrant,
        event_id: str,
        expected: DraftReceipt,
        commit: str,
        operation_id: str,
    ) -> None:
        """Recheck authority and evidence then CAS the exact open PR head once."""
        ...


def _verified_scope(
    event_id: str, cancelled: Event | None
) -> tuple[GitHubRemote, FeedbackBroker, ContributionFeedback]:
    binding = current_contribution()
    if (
        binding is None
        or not isinstance(binding.broker, FeedbackBroker)
        or not _ID.fullmatch(event_id)
    ):
        raise ContributionError("Missing execution-bound feedback authority")
    grant = binding.grant
    binding.require(grant.checkout, "feedback")
    checkout = CheckedOutRepository(grant.checkout, grant.target.repository)
    remote = GitHubRemote(checkout, client=None, cancelled=cancelled)
    remote.require("feedback")
    event = binding.broker.feedback(grant, event_id)
    pr = event.original
    if (
        event.event_id != event_id
        or event.kind not in {"changes_requested", "check_failed"}
        or event.open is not True
        or len(event.summary) > 16_000
        or type(event.head_repository_id) is not int
        or event.head_repository_id != grant.target.repository_id
        or type(pr.repository_id) is not int
        or pr.repository_id != grant.target.repository_id
        or pr.head != hosted_branch(grant.contribution_id)
        or pr.base != grant.target.base
        or pr.base == pr.head
        or pr.sha == grant.target.base_sha
        or not _SHA.fullmatch(pr.sha)
        or type(pr.number) is not int
        or pr.number < 1
        or pr.url.lower() != f"https://github.com/{checkout.name}/pull/{pr.number}"
    ):
        raise ContributionError("Feedback does not match the authorized draft")
    remote.require("feedback")
    return remote, binding.broker, event


def _confirm(remote: GitHubRemote, expected: DraftReceipt) -> None:
    try:
        pull = remote.lookup(expected.head)
        revision = remote.branch_tip(expected.head)
        base = remote.branch_tip(expected.base)
    except Exception as exc:
        raise UnknownOutcome("Cannot verify the current PR and both refs") from exc
    if pull != expected or revision != expected.sha or base != remote.target.base_sha:
        raise ContributionError("PR identity, head or base changed")
    remote.require("feedback")


def load_feedback(
    event_id: str, *, cancelled: Event | None = None
) -> ContributionFeedback:
    """Read verified, bounded feedback for a fresh repair execution."""
    remote, _, event = _verified_scope(event_id, cancelled)
    _confirm(remote, event.original)
    if remote.checkout.git("rev-parse", "HEAD") != event.original.sha:
        raise ContributionError("Repair checkout must start at the reviewed commit")
    return event


@dataclass(frozen=True)
class _Intent:
    operation: str
    tree: str
    commit: str

    @classmethod
    def load(cls, path: Path, operation: str) -> _Intent:
        try:
            record = cls(**json.loads(path.read_text(encoding="utf-8")))
            if record.operation != operation or not (
                _SHA.fullmatch(record.tree) and _SHA.fullmatch(record.commit)
            ):
                raise ValueError
            return record
        except (OSError, TypeError, ValueError) as exc:
            raise ContributionError("Repair intent needs inspection") from exc


def _checks(
    remote: GitHubRemote, broker: FeedbackBroker, event_id: str, tree: str
) -> tuple[str, ...]:
    binding = remote.binding
    if binding is None:
        raise ContributionError("Unbound repair")
    remote.require("feedback")
    checks = broker.checks(binding.grant, event_id, tree)
    if not isinstance(checks, tuple) or not 0 < len(checks) <= 64:
        raise ContributionError("Missing required repair checks")
    labels: set[str] = set()
    for item in checks:
        if (
            not isinstance(item, RepairCheck)
            or not _ID.fullmatch(item.check_id)
            or item.check_id in labels
            or item.passed is not True
            or item.tree != tree
        ):
            raise ContributionError("Repair checks are incomplete or stale")
        labels.add(item.check_id)
    return tuple(sorted(labels))


def publish_repair(event_id: str, *, cancelled: Event | None = None) -> RepairReceipt:
    """Advance the owned PR once, or reconcile an already attempted update.

    Supply an isolated checkout based on the reviewed commit. The trusted host
    validates the candidate before granting repair. A subsequent call after an
    ambiguous write only reads back the original candidate and current PR.
    """
    remote, broker, event = _verified_scope(event_id, cancelled)
    binding = remote.binding
    if binding is None:
        raise ContributionError("Unbound repair")
    grant = binding.grant
    pr = event.original
    checkout = remote.checkout
    key = _digest("repair", pr.repository_id, grant.contribution_id, event_id)
    operation = _digest(key, event.kind, asdict(pr), sorted(grant.paths))
    path, lock = _receipt_paths(remote, key)
    with store_lock(path), interprocess_lock(lock):
        remote.require("feedback")
        attempted = path.exists()
        if attempted:
            intent = _Intent.load(path, operation)
            tree = intent.tree
            checkout.verify_tree(pr.sha, tree, grant.paths)
        else:
            remote.require("repair")
            _confirm(remote, pr)
            if checkout.git("rev-parse", "HEAD") != pr.sha:
                raise ContributionError("The checkout moved since review")
            remote.require("commit")
            tree = checkout.prepare_tree(pr.sha, grant.paths)
        checks = _checks(remote, broker, event_id, tree)
        branch = f"penguin/repair-{key[:24]}"
        message = f"fix: address {event.kind}\n\nPenguin-Repair: {operation}"
        if attempted:
            commit = intent.commit
            if checkout.git("show", "-s", "--format=%T%n%P%n%B", commit) != (
                f"{tree}\n{pr.sha}\n{message}"
            ):
                raise ContributionError("Repair intent does not match the commit")
        else:
            remote.require("commit")
            commit = checkout.prepared_commit(
                branch=branch, parent=pr.sha, tree=tree, message=message
            )
            _confirm(remote, pr)
            remote.require("repair")
            intent = _Intent(operation, tree, commit)
            atomic_write_text(path, json.dumps(asdict(intent), sort_keys=True))
            try:
                remote.require("repair")
                broker.advance(grant, event_id, pr, commit, operation)
            except Exception as exc:
                raise UnknownOutcome("Repair outcome needs reconciliation") from exc
        expected = replace(pr, sha=commit)
        try:
            _confirm(remote, expected)
        except ContributionError as exc:
            raise UnknownOutcome("Repair has no confirmed remote revision") from exc
        return RepairReceipt(expected, event_id, pr.sha, tree, checks)
