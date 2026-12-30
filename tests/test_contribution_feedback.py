"""Offline review and CI repair using an isolated checkout and real bare refs."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from typing import TYPE_CHECKING

import pytest

from penguin.project.contribution import UnknownOutcome, publish_task
from penguin.project.contribution_feedback import (
    ContributionFeedback,
    RepairCheck,
    load_feedback,
    publish_repair,
)
from penguin.project.contribution_git import CheckedOutRepository, ContributionError
from penguin.project.contribution_remote import (
    ContributionGrant,
    DraftReceipt,
    GitHubRemote,
    bind_contribution,
)
from penguin.system.execution_context import execution_context_scope
from tests.contribution_fixtures import SLUG, TASK, VALIDATED, Broker, _git, make_repo

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from types import SimpleNamespace


class Host(Broker):
    """The host authenticates events and check evidence outside the checkout."""

    event: ContributionFeedback
    can_repair = True
    check_fault = ""
    updates = 0
    issued = ""
    cancellation: Event | None = None

    def authorize(self, grant: ContributionGrant, operation: str) -> bool:
        if operation in {"feedback", "repair"}:
            return (
                grant == self.grant
                and not self.revoked
                and (operation == "feedback" or self.can_repair)
            )
        return super().authorize(grant, operation)

    def feedback(self, grant: ContributionGrant, event_id: str) -> ContributionFeedback:
        assert self.authorize(grant, "feedback")
        return self.event

    def checks(
        self, grant: ContributionGrant, event_id: str, tree: str
    ) -> tuple[RepairCheck, ...]:
        assert self.authorize(grant, "feedback")
        assert event_id == self.event.event_id
        if self.cancellation:
            self.cancellation.set()
        if self.check_fault == "revoke":
            self.revoked = True
        if self.check_fault == "missing":
            return ()
        if self.check_fault == "stale":
            tree = self.event.original.sha
        result = RepairCheck("unit", tree, self.check_fault != "failed")
        if self.check_fault == "duplicate":
            return (result, result)
        return (result, RepairCheck("lint", tree, True))

    def advance(
        self,
        grant: ContributionGrant,
        event_id: str,
        expected: DraftReceipt,
        commit: str,
        operation_id: str,
    ) -> None:
        assert self.authorize(grant, "repair")
        assert self.pr == self.event.original == expected
        assert event_id == self.event.event_id
        assert _git(grant.checkout, "show", "-s", "--format=%P", commit) == expected.sha
        assert not self.issued
        self.issued = operation_id
        self.updates += 1
        if self.fault == "before":
            raise TimeoutError
        ref = "refs/heads/" + expected.head
        if self.fault == "race":
            _git(self.bare, "update-ref", ref, grant.target.base_sha, expected.sha)
        _git(
            grant.checkout,
            "push",
            f"--force-with-lease={ref}:{expected.sha}",
            str(self.bare),
            f"{commit}:{ref}",
        )
        if self.fault != "delayed":
            self.pr = replace(expected, sha=commit)
        if self.fault == "after":
            raise ConnectionError


@pytest.fixture
def draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = make_repo(tmp_path, monkeypatch)
    host = state.broker = Host(state.grant, state.bare)
    with _bound(state):
        remote = GitHubRemote(CheckedOutRepository(state.root, SLUG), None)
        assert publish_task(remote, TASK, VALIDATED)["status"] == "created"
    assert host.pr is not None
    host.event = ContributionFeedback(
        "check-24", "check_failed", host.pr, 42, True, "private failure text"
    )
    _git(state.root, "restore", "--worktree", "--", "note.txt")
    _git(state.root, "switch", "--detach", host.pr.sha)
    (state.root / "note.txt").write_text("repair\n")
    # Admission mints a new execution for feedback on the same contribution.
    state.ctx = replace(state.ctx, request_id="repair-run")
    state.grant = host.grant = replace(state.grant, run_id="repair-run")
    return state


@contextmanager
def _bound(state: SimpleNamespace) -> Iterator[None]:
    with (
        execution_context_scope(state.ctx),
        bind_contribution(state.grant, state.broker),
    ):
        yield


@pytest.mark.parametrize("fault", ["", "after", "delayed"])
def test_verified_repair_survives_lost_or_delayed_acknowledgement(
    draft: SimpleNamespace, fault: str
) -> None:
    r, host = draft, draft.broker
    host.fault = fault
    if not fault:
        host.event = replace(host.event, kind="changes_requested")
    before = host.pr
    index = _git(r.root, "write-tree")
    with _bound(r):
        assert load_feedback("check-24") == host.event
        if fault:
            with pytest.raises(UnknownOutcome):
                publish_repair("check-24")
            if fault == "delayed":
                tip = _git(r.bare, "rev-parse", before.head)
                host.pr = replace(before, sha=tip)
        receipt = publish_repair("check-24")
    with _bound(r):
        assert publish_repair("check-24") == receipt
        with pytest.raises(ContributionError):
            load_feedback("check-24")
    assert host.updates == 1 and host.effects == ["push", "draft"]
    assert receipt.checks == ("lint", "unit")
    assert receipt.previous_sha == before.sha
    assert receipt.pull == host.pr and receipt.pull.sha != before.sha
    assert _git(r.root, "write-tree") == index
    assert _git(r.root, "rev-parse", "HEAD") == before.sha
    assert _git(r.bare, "rev-parse", "trunk") == r.grant.target.base_sha
    assert _git(r.bare, "show", before.head + ":note.txt") == "repair"
    for path in (r.root / ".git/penguin-contributions").glob("*.json"):
        data = path.read_text()
        assert json.loads(data) and "private failure" not in data


@pytest.mark.parametrize("fault", ["before", "race"])
def test_no_blind_repetition_or_overwrite_after_an_unknown_update(
    draft: SimpleNamespace, fault: str
) -> None:
    host = draft.broker
    host.fault = fault
    with _bound(draft):
        for _ in range(2):
            with pytest.raises(UnknownOutcome):
                publish_repair("check-24")
    expected = draft.grant.target.base_sha if fault == "race" else host.pr.sha
    assert _git(draft.bare, "rev-parse", host.pr.head) == expected
    assert host.updates == 1


def test_no_forged_feedback_fork_or_changed_subject(draft: SimpleNamespace) -> None:
    host = draft.broker
    event, pr = host.event, host.pr
    with _bound(draft):
        for bad in (
            replace(event, event_id="other"),
            replace(event, head_repository_id=91),
            replace(event, open=False),
            replace(event, summary="x" * 16_001),
            replace(event, original=replace(pr, head="trunk")),
            replace(event, original=replace(pr, base="other")),
            replace(event, original=replace(pr, number=89)),
            replace(event, original=replace(pr, sha="a" * 40)),
            replace(event, original=replace(pr, url="https://example.invalid/")),
        ):
            host.event = bad
            with pytest.raises(ContributionError):
                publish_repair("check-24")
        host.event = event
        host.can_repair = False
        assert load_feedback("check-24") == event
        with pytest.raises(ContributionError):
            publish_repair("check-24")
    assert host.updates == 0


def test_repair_requires_owned_paths_live_authority_and_tree_checks(
    draft: SimpleNamespace,
) -> None:
    host = draft.broker
    with _bound(draft):
        (draft.root / "old.txt").write_text("unapproved\n")
        with pytest.raises(ContributionError):
            publish_repair("check-24")
        _git(draft.root, "restore", "--worktree", "--", "old.txt")
        for bad in ("missing", "stale", "failed", "duplicate"):
            host.check_fault = bad
            with pytest.raises(ContributionError):
                publish_repair("check-24")
        host.check_fault = ""
        host.cancellation = Event()
        with pytest.raises(ContributionError):
            publish_repair("check-24", cancelled=host.cancellation)
        host.cancellation = None
        host.check_fault = "revoke"
        with pytest.raises(ContributionError):
            publish_repair("check-24")
    assert host.updates == 0


def test_draft_only_broker_cannot_implicitly_authorize_updates(
    draft: SimpleNamespace,
) -> None:
    draft.broker = Broker(draft.grant, draft.bare)
    with _bound(draft), pytest.raises(ContributionError):
        publish_repair("check-24")
    with pytest.raises(ContributionError):
        load_feedback("check-24")
