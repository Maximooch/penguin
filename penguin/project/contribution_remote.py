"""Verified GitHub and execution-scoped publication boundaries."""

from __future__ import annotations

import math
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Protocol

from penguin.system.execution_context import get_current_execution_context

from .contribution_git import CheckedOutRepository, ContributionError, hosted_execution

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "ContributionGrant",
    "DraftReceipt",
    "ExecutionBroker",
    "GitHubRemote",
    "RepositoryTarget",
    "bind_contribution",
    "current_contribution",
]


@dataclass(frozen=True)
class RepositoryTarget:
    """Immutable destination supplied by the repository authority."""

    repository: str
    repository_id: int
    base: str
    base_sha: str

    def validate(self, checkout: CheckedOutRepository) -> None:
        """Reject aliases, missing identities and unverified bases."""
        if (
            self.repository.lower() != checkout.name
            or type(self.repository_id) is not int
            or self.repository_id < 1
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.base_sha)
            or not self.base
            or self.base.startswith("-")
        ):
            raise ContributionError("Invalid repository or base identity")
        checkout.git("check-ref-format", "refs/heads/" + self.base)


@dataclass(frozen=True)
class DraftReceipt:
    """Reconciled PR head and base read back from the hosting service."""

    repository_id: int
    head: str
    sha: str
    base: str
    number: int
    url: str


@dataclass(frozen=True)
class ContributionGrant:
    """Server-supplied context for a single hosted run. Contains no bearer token."""

    target: RepositoryTarget
    contribution_id: str
    checkout: Path
    workspace: Path
    requester: str
    session_id: str
    agent_id: str
    run_id: str
    paths: tuple[str, ...]
    expires_at: float


class ExecutionBroker(Protocol):
    """Link must reauthorize the bound operation where its side effect occurs."""

    def authorize(self, grant: ContributionGrant, operation: str) -> bool: ...

    def branch_tip(self, grant: ContributionGrant, branch: str) -> str | None: ...

    def push_new(self, grant: ContributionGrant, branch: str, sha: str) -> None: ...

    def lookup(self, grant: ContributionGrant, branch: str) -> DraftReceipt | None: ...

    def create_draft(
        self, grant: ContributionGrant, branch: str, sha: str, title: str, body: str
    ) -> None: ...


@dataclass(frozen=True)
class _Binding:
    grant: ContributionGrant
    broker: ExecutionBroker
    closed: Event = field(default_factory=Event)

    def require(self, root: Path, operation: str) -> None:
        grant = self.grant
        ctx = get_current_execution_context()
        if (
            self.closed.is_set()
            or ctx is None
            or not all(
                (
                    grant.requester,
                    grant.run_id,
                    grant.agent_id,
                    grant.session_id,
                    grant.contribution_id,
                    grant.paths,
                )
            )
            or root.resolve() != grant.checkout.resolve()
            or not ctx.project_root
            or root.resolve() != Path(ctx.project_root).resolve()
            or not ctx.workspace_root
            or Path(ctx.workspace_root).resolve() != grant.workspace.resolve()
            or ctx.agent_id != grant.agent_id
            or ctx.request_id != grant.run_id
            or ctx.session_id != grant.session_id
            or not math.isfinite(grant.expires_at)
            or not grant.expires_at > time.time()
            or self.broker.authorize(grant, operation) is not True
            or self.closed.is_set()
            or not grant.expires_at > time.time()
        ):
            raise ContributionError(
                "The hosted contribution does not have an active grant"
            )


_ACTIVE: ContextVar[_Binding | None] = ContextVar("hosted_contribution", default=None)


@contextmanager
def bind_contribution(
    grant: ContributionGrant, broker: ExecutionBroker
) -> Iterator[None]:
    """Bind a transport in trusted launch code, outside model-supplied arguments."""
    binding = _Binding(grant, broker)
    binding.require(grant.checkout, "inspect")
    token = _ACTIVE.set(binding)
    try:
        yield
    finally:
        binding.closed.set()
        _ACTIVE.reset(token)


def current_contribution() -> _Binding | None:
    """Return the current host-owned authority, if any."""
    return _ACTIVE.get()


class GitHubRemote:
    """Use the host broker when bound, otherwise a verified local GitHub client."""

    def __init__(
        self,
        checkout: CheckedOutRepository,
        client: Any,
        cancelled: Event | None = None,
    ) -> None:
        self.checkout = checkout
        self.cancelled = cancelled or Event()
        self.binding = current_contribution()
        self.repo = None
        if self.binding:
            self.require("inspect")
            self.target = self.binding.grant.target
        elif hosted_execution() or client is None:
            raise ContributionError("No authorized GitHub publication transport")
        else:
            self.repo = client.get_repo(checkout.name)
            base = self.repo.default_branch
            self.target = RepositoryTarget(
                self.repo.full_name,
                self.repo.id,
                base,
                self.repo.get_branch(base).commit.sha,
            )
        self.target.validate(checkout)

    def require(self, operation: str) -> None:
        """Recheck authority and checkout at every protected boundary."""
        if self.cancelled.is_set():
            raise ContributionError("Publication was cancelled")
        if self.binding:
            if self.binding is not current_contribution():
                raise ContributionError("Contribution belongs to a different run")
            self.binding.require(self.checkout.root, operation)
        elif hosted_execution() or current_contribution() is not None:
            raise ContributionError("Direct publication is unavailable in hosted mode")
        self.checkout.verify_remote()
        if self.cancelled.is_set():
            raise ContributionError("Publication was cancelled")

    def branch_tip(self, branch: str) -> str | None:
        """An absent ref differs from a failed lookup."""
        self.require("inspect")
        if self.binding:
            return self.binding.broker.branch_tip(self.binding.grant, branch)
        try:
            return self.repo.get_git_ref("heads/" + branch).object.sha
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return None
            raise

    def push_new(self, branch: str, sha: str) -> None:
        """Never push directly from a hosted runtime."""
        self.require("push")
        if self.binding:
            self.binding.broker.push_new(self.binding.grant, branch, sha)
        else:
            self.checkout.publish_new_branch(branch, sha)

    def lookup(self, branch: str) -> DraftReceipt | None:
        """Match a PR on the exact repository and head, including closed drafts."""
        self.require("inspect")
        if self.binding:
            return self.binding.broker.lookup(self.binding.grant, branch)
        owner = self.checkout.name.split("/")[0]
        pulls = self.repo.get_pulls(state="all", head=f"{owner}:{branch}")
        for pr in pulls:
            if pr.head.ref != branch:
                continue
            if (
                pr.head.repo.id != self.target.repository_id
                or pr.base.repo.id != self.target.repository_id
                or pr.state != "open"
            ):
                raise ContributionError("The contribution branch has a conflicting PR")
            return DraftReceipt(
                pr.base.repo.id,
                pr.head.ref,
                pr.head.sha,
                pr.base.ref,
                pr.number,
                pr.html_url,
            )
        return None

    def create_draft(self, branch: str, sha: str, title: str, body: str) -> None:
        """Request a draft only after observing the matching pushed commit."""
        self.require("draft")
        if self.binding:
            self.binding.broker.create_draft(
                self.binding.grant, branch, sha, title, body
            )
        else:
            self.repo.create_pull(
                title=title, body=body, head=branch, base=self.target.base, draft=True
            )
