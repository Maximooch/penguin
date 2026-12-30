"""Re-fetch GitHub subjects and verify current collaborator authority."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Any, Protocol

from penguin.project.contribution_git import hosted_execution
from penguin.project.git_manager import _get_github_app_client

from .github_delivery import Delivery, digest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from threading import Event

__all__ = [
    "Authority",
    "AuthorizedSubject",
    "GitHubAuthority",
    "authorize_destination",
    "command_for",
    "is_bot",
]

_MENTION = re.compile(r"(?i)^\s*@penguin[ \t]+([a-z][a-z0-9_-]*)\b")
_COMMANDS = {"review", "plan", "summarize", "fix"}


def is_bot(login: str, kind: str) -> bool:
    """Never answer a bot or a comment emitted by the same integration."""
    return kind.lower() == "bot" or login.lower().endswith("[bot]")


def command_for(text: str) -> str | None:
    """Only an explicit leading mention can request a command."""
    match = _MENTION.match(text)
    if not match or "<!-- penguin-delivery:" in text.lower():
        return None
    command = match[1].lower()
    return command if command in _COMMANDS else "question"


def authorize_destination(job: Delivery) -> None:
    """Recheck repository and installation allowlists even after a restart."""
    allowed = os.getenv("GITHUB_REPOSITORY", "").strip().lower()
    if not allowed or allowed != job.repository:
        raise PermissionError("Repository is not enabled")
    installation = os.getenv("GITHUB_APP_INSTALLATION_ID", "").strip()
    repo_id = os.getenv("PENGUIN_GITHUB_REPOSITORY_ID", "").strip()
    if installation and installation != str(job.installation):
        raise PermissionError("Installation mismatch")
    if repo_id and repo_id != str(job.repo_id):
        raise PermissionError("Repository ID mismatch")
    if not job.comment_id and os.getenv("PENGUIN_GITHUB_AUTO_REVIEW") != "true":
        raise PermissionError("Automatic review is disabled")


@dataclass(frozen=True)
class AuthorizedSubject:
    """Bounded input authorized for the selected command, held in memory only."""

    key: str
    title: str
    body: str
    question: str
    head: str = ""
    patches: tuple[str, ...] = ()
    comments: tuple[str, ...] = ()


class Authority(Protocol):
    """Trusted local installation or host-owned operation broker."""

    def load(self, job: Delivery) -> AuthorizedSubject: ...

    def publish(
        self, job: Delivery, subject: AuthorizedSubject, body: str, *, cancelled: Event
    ) -> int:
        """Check cancellation and current authority immediately before posting."""
        ...

    def reconcile(self, job: Delivery, reply_hash: str) -> int | None: ...


def _client() -> Any:
    if hosted_execution():
        raise PermissionError("Hosted commands require the execution broker")
    app = os.getenv("GITHUB_APP_ID")
    installation = os.getenv("GITHUB_APP_INSTALLATION_ID")
    key = os.getenv("GITHUB_APP_PRIVATE_KEY_PATH")
    if app or installation or key:
        if not (app and installation and key):
            raise PermissionError("Incomplete GitHub App configuration")
        client = _get_github_app_client(app, key, installation)
        if client is None:
            raise PermissionError("GitHub App unavailable")
        return client
    token = os.getenv("GITHUB_TOKEN")
    if not token:
        raise PermissionError("No GitHub authority configured")
    from github import Auth, Github

    return Github(auth=Auth.Token(token), retry=0, timeout=15)


def _patches(files: Iterator[Any]) -> tuple[str, ...]:
    remaining = 32000
    out = []
    for file in islice(files, 30):
        chunk = f"{file.filename}\n{file.patch or '[patch unavailable]'}"
        out.append(chunk[: min(remaining, 5000)])
        remaining -= len(out[-1])
        if not remaining:
            break
    return tuple(out)


def _confirmed_issue(client: Any, job: Delivery) -> tuple[Any, Any, str, str]:
    authorize_destination(job)
    repo = client.get_repo(job.repository)
    if repo.id != job.repo_id or repo.full_name.lower() != job.repository:
        raise PermissionError("Repository identity changed")
    actor = client.get_user(job.actor)
    if (
        actor.id != job.actor_id
        or actor.login.lower() != job.actor
        or is_bot(actor.login, actor.type)
    ):
        raise PermissionError("Actor identity changed")
    if repo.get_collaborator_permission(actor.login) not in {
        "write",
        "admin",
        "maintain",
    }:
        raise PermissionError("A current repository writer is required")
    issue = repo.get_issue(number=job.number)
    if issue.state != "open" or issue.number != job.number:
        raise PermissionError("Issue is closed or unavailable")
    question = ""
    if job.comment_id:
        comment = issue.get_comment(job.comment_id)
        question = comment.body or ""
        if (
            comment.id != job.comment_id
            or comment.user.id != actor.id
            or comment.issue_url != issue.url
            or digest(question) != job.body_hash
            or command_for(question) != job.command
            or is_bot(comment.user.login, comment.user.type)
        ):
            raise PermissionError("Command changed since delivery")
    elif job.command != "review" or not job.head:
        raise PermissionError("Unsupported automatic command")
    head = ""
    if issue.pull_request:
        pr = repo.get_pull(job.number)
        if pr.state != "open" or pr.base.repo.id != job.repo_id:
            raise PermissionError("Invalid pull request scope")
        head = pr.head.sha
        if not job.comment_id and pr.draft:
            raise PermissionError("Automatic review is disabled for drafts")
    if job.head and head != job.head:
        raise PermissionError("Pull request head moved")
    if job.command == "review" and not head:
        raise PermissionError("A review requires a pull request")
    return repo, issue, question, head


class GitHubAuthority:
    """Perform reads and writes through fresh installation or local credentials."""

    def load(self, job: Delivery) -> AuthorizedSubject:
        with _client() as client:
            repo, issue, question, head = _confirmed_issue(client, job)
            patches: tuple[str, ...] = ()
            if head:
                pr = repo.get_pull(job.number)
                if pr.head.sha != head:
                    raise PermissionError("Pull request head changed")
                patches = _patches(iter(pr.get_files()))
            comments = tuple(
                (item.body or "")[:1000]
                for item in islice(issue.get_comments(), 12)
                if item.id != job.comment_id
            )
            return AuthorizedSubject(
                job.key,
                (issue.title or "")[:300],
                (issue.body or "")[:10000],
                question[:4000],
                head,
                patches,
                comments,
            )

    def publish(
        self, job: Delivery, subject: AuthorizedSubject, body: str, *, cancelled: Event
    ) -> int:
        """Fence a slow authorization lookup if the owning turn was cancelled."""
        with _client() as client:
            _, issue, _, head = _confirmed_issue(client, job)
            if subject.key != job.key or subject.head != head:
                raise PermissionError("Publication belongs to another subject")
            if cancelled.is_set():
                raise InterruptedError("Publication cancelled")
            comment = issue.create_comment(body)
            if comment.issue_url != issue.url or comment.body != body:
                raise RuntimeError("Unconfirmed GitHub result")
            return comment.id

    def reconcile(self, job: Delivery, reply_hash: str) -> int | None:
        """Find our exact output after an acknowledgement was lost, never repost."""
        with _client() as client:
            _, issue, _, _ = _confirmed_issue(client, job)
            app_id = os.getenv("GITHUB_APP_ID")
            user_id = None if app_id else client.get_user().id
            for comment in islice(issue.get_comments(), 500):
                if digest(comment.body or "") != reply_hash:
                    continue
                if app_id:
                    app = (comment.raw_data or {}).get("performed_via_github_app") or {}
                    if str(app.get("id")) != app_id:
                        continue
                elif comment.user.id != user_id:
                    continue
                return comment.id
        return None
