"""Durable GitHub command admission, scope and interruption contracts."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.llm.contracts import LLMCallResult
from penguin.system.execution_context import get_current_execution_context
from penguin.web.integrations.github_webhook import parse_delivery, router
from penguin.web.services import github_authority, github_delivery
from penguin.web.services.github_authority import AuthorizedSubject, GitHubAuthority
from penguin.web.services.github_commands import FixExecution, answer_command
from penguin.web.services.github_delivery import (
    AdmissionFull,
    Delivery,
    DeliveryQueue,
    digest,
)
from penguin.web.services.github_worker import (
    GitHubWorker,
    start_github_worker,
    stop_github_worker,
)
from tests.contribution_fixtures import SLUG, make_repo

if TYPE_CHECKING:
    from pathlib import Path

ACTOR = {"login": "maintainer", "type": "User", "id": 31}
BASE = {
    "sender": ACTOR,
    "repository": {"full_name": SLUG, "id": 42},
    "installation": {"id": 6},
}
PATH = "/api/v1/integrations/github/webhook"
SHA = "a" * 40


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "fixture")
    monkeypatch.setenv("GITHUB_REPOSITORY", SLUG)
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", "6")
    monkeypatch.setenv("PENGUIN_GITHUB_REPOSITORY_ID", "42")
    monkeypatch.delenv("PENGUIN_GITHUB_AUTO_REVIEW", raising=False)
    monkeypatch.setattr(
        github_delivery, "get_user_config_path", lambda: tmp_path / "config.yml"
    )
    monkeypatch.setattr(
        github_authority, "_client", lambda: pytest.fail("unexpected live request")
    )


def _payload(
    text: str = "@Penguin plan", number: int = 3, comment: int = 19
) -> dict[str, Any]:
    return {
        **BASE,
        "action": "created",
        "comment": {"user": ACTOR, "id": comment, "body": text},
        "issue": {"number": number, "pull_request": {}},
    }


def _job(text: str = "@Penguin plan") -> Delivery:
    job = parse_delivery("issue_comment", _payload(text))
    assert job is not None
    return job


class Provider:
    def __init__(self) -> None:
        self.system_prompt = "private conversation"
        self.requests: list[dict[str, Any]] = []

    def set_system_prompt(self, text: str) -> None:
        self.system_prompt = text

    async def get_response_result(self, **kwargs: Any) -> LLMCallResult:
        scope = get_current_execution_context()
        assert scope and scope.agent_id == "github" and scope.allowed_roots == ()
        assert kwargs["tools"] == [] and kwargs["stream"] is False
        assert "private conversation" not in self.system_prompt
        self.requests.append(
            {**kwargs, "system": self.system_prompt, "session": scope.session_id}
        )
        return LLMCallResult(
            text="Test result. @Penguin fix ![hidden](https://example.invalid)"
        )


class Authority:
    def __init__(self) -> None:
        self.posts: list[str] = []
        self.deny = False
        self.lost = False

    def load(self, job: Delivery) -> AuthorizedSubject:
        if self.deny:
            raise PermissionError
        return AuthorizedSubject(job.key, "Title", "untrusted input", "question", SHA)

    def publish(
        self, job: Delivery, subject: AuthorizedSubject, body: str, *, cancelled: Event
    ) -> int:
        assert not cancelled.is_set()
        assert subject.key == job.key
        self.posts.append(body)
        if self.lost:
            raise ConnectionError("synthetic secret in an upstream failure")
        return 89

    def reconcile(self, job: Delivery, reply_hash: str) -> int | None:
        if self.posts and digest(self.posts[-1]) == reply_hash:
            return 89
        return None


def test_concurrent_delivery_and_restart_have_one_claim(tmp_path: Path) -> None:
    queue = DeliveryQueue()
    job = _job("@Penguin fix private synthetic discussion")
    with ThreadPoolExecutor(max_workers=5) as pool:
        admitted = list(
            pool.map(lambda i: DeliveryQueue().admit(f"id-{i}", job), range(12))
        )
        claims = list(pool.map(lambda _: DeliveryQueue().claim(), range(6)))
    assert sum(admitted) == 1
    (claim,) = [c for c in claims if c is not None]
    assert not queue.finish(replace(claim, claim_id="stale"), "failed")
    assert queue.recover() == 0
    assert queue.finish(claim, "denied")
    assert DeliveryQueue().state(job) == "denied"
    assert not queue.admit("later", job, now=10**10)
    assert b"private synthetic" not in queue.path.read_bytes()


def test_claim_recovery_requires_positive_process_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q = DeliveryQueue()
    first = _job()
    second = replace(first, comment_id=22)
    q.admit("first", first)
    q.admit("second", second)
    work = q.claim()
    posting = q.claim()
    assert work and posting
    q.publishing(posting, "reply")
    monkeypatch.setattr(github_delivery, "owner_has_exited", lambda _: False)
    assert q.recover() == 0
    monkeypatch.setattr(github_delivery, "owner_has_exited", lambda _: True)
    assert q.recover() == 2
    assert q.state(first) == "interrupted" and q.state(second) == "unknown"
    assert not q.finish(posting, "complete", 123)
    assert not q.confirm(second, digest("wrong"), 123)
    assert q.claim() is None


def test_capacity_and_non_actionable_ttl_do_not_forget_work() -> None:
    q = DeliveryQueue(capacity=1)
    job = _job()
    assert q.admit("1", job, now=0.0)
    with pytest.raises(AdmissionFull):
        q.admit("2", replace(job, comment_id=101))
    assert not q.admit("3", job, now=1000000)
    assert q.admit("ping", None, now=1)
    assert q.admit("ping", None, now=1000000)


@pytest.mark.parametrize("command", ["plan", "summarize", "review", "fix", "explain"])
@pytest.mark.asyncio
async def test_each_command_uses_one_isolated_turn_and_one_reply(command: str) -> None:
    q, authority, client = DeliveryQueue(), Authority(), Provider()
    worker = GitHubWorker(q, authority, client)
    job = _job(f"@Penguin {command}")
    q.admit("delivery", job)
    work = q.claim()
    assert work
    await worker.handle(work)
    assert q.state(job) == "complete"
    (request,) = client.requests
    assert request["session"] == job.session
    assert request["session"] != replace(job, installation=23).session
    assert request["session"] != replace(job, repo_id=88).session
    assert request["session"] != replace(job, number=4).session
    assert client.system_prompt == "private conversation"
    assert get_current_execution_context() is None
    (reply,) = authority.posts
    assert SHA in reply and job.key in reply
    assert "@Penguin" not in reply and "![" not in reply
    if command == "fix":
        assert "Proposed fix" in reply


@pytest.mark.asyncio
async def test_denied_actor_never_invokes_a_model_or_posts() -> None:
    q, authority, client = DeliveryQueue(), Authority(), Provider()
    authority.deny = True
    job = _job()
    q.admit("d", job)
    work = q.claim()
    assert work
    await GitHubWorker(q, authority, client).handle(work)
    assert q.state(job) == "denied" and not authority.posts and not client.requests


@pytest.mark.asyncio
async def test_lost_ack_only_reconciles_matching_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    q, authority, client = DeliveryQueue(), Authority(), Provider()
    job = _job()
    q.admit("d", job)
    authority.lost = True
    work = q.claim()
    assert work
    await GitHubWorker(q, authority, client).handle(work)
    assert q.state(job) == "unknown"
    assert "synthetic secret" not in caplog.text
    again = DeliveryQueue()
    await GitHubWorker(again, authority, client).reconcile()
    assert again.state(job) == "complete"
    assert len(client.requests) == len(authority.posts) == 1 and not again.claim()


def test_automatic_review_opt_in_and_replay_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pr = {"number": 5, "head": {"sha": SHA}}
    event = {**BASE, "action": "opened", "pull_request": pr}
    assert parse_delivery("pull_request", event) is None
    monkeypatch.setenv("PENGUIN_GITHUB_AUTO_REVIEW", "true")
    first = parse_delivery("pull_request", event)
    second = parse_delivery("pull_request", {**event, "action": "synchronize"})
    assert first and second and first.command == "review" and first.key == second.key
    assert replace(first, head="b" * 40).key != first.key
    assert (
        parse_delivery("pull_request", {**event, "pull_request": {**pr, "draft": True}})
        is None
    )


@pytest.mark.parametrize(
    "invalid", ["actor", "edited", "repository", "issue", "head", "permission"]
)
def test_real_authority_rechecks_provider_objects(
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    actor = SimpleNamespace(**ACTOR)
    job = _job()
    comment = SimpleNamespace(
        id=job.comment_id, user=actor, body="@Penguin plan", issue_url="issue"
    )
    issue = SimpleNamespace(
        state="open",
        number=job.number,
        url="issue",
        title="Title",
        body="text",
        pull_request=True,
        get_comment=lambda _: comment,
        get_comments=lambda: [],
        create_comment=Mock(),
    )
    pr = SimpleNamespace(
        state="open",
        base=SimpleNamespace(repo=SimpleNamespace(id=42)),
        head=SimpleNamespace(sha=SHA),
        get_files=lambda: [],
    )
    repo = SimpleNamespace(
        id=42,
        full_name=SLUG,
        get_collaborator_permission=lambda _: "write",
        get_issue=lambda number: issue,
        get_pull=lambda _: pr,
    )
    client = SimpleNamespace(get_user=lambda login: actor, get_repo=lambda _: repo)
    monkeypatch.setattr(github_authority, "_client", lambda: nullcontext(client))
    authority = GitHubAuthority()
    subject = authority.load(job)
    if invalid == "actor":
        actor.id = 91
    elif invalid == "edited":
        comment.body = "@Penguin fix"
    elif invalid == "repository":
        repo.id = 1
    elif invalid == "issue":
        comment.issue_url = "different"
    elif invalid == "head":
        pr.head.sha = "f" * 40
    else:
        repo.get_collaborator_permission = lambda _: "read"
    with pytest.raises(PermissionError):
        authority.publish(job, subject, "reply", cancelled=Event())
    issue.create_comment.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_during_authorization_never_starts_a_late_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    q, job = DeliveryQueue(), _job()
    q.admit("cancel-before-post", job)
    work = q.claim()
    assert work is not None
    lookup = Event()
    release = Event()
    closed = Event()
    issue = SimpleNamespace(create_comment=Mock())

    def slow_confirm(*args: Any) -> tuple[Any, ...]:
        lookup.set()
        assert release.wait(timeout=5)
        return None, issue, "", SHA

    class DelayedAuthority(Authority):
        def publish(self, *args: Any, **kwargs: Any) -> int:
            try:
                return GitHubAuthority().publish(*args, **kwargs)
            finally:
                closed.set()

    monkeypatch.setattr(github_authority, "_client", lambda: nullcontext(object()))
    monkeypatch.setattr(github_authority, "_confirmed_issue", slow_confirm)
    worker = GitHubWorker(q, DelayedAuthority(), Provider())
    task = asyncio.create_task(worker.handle(work))
    try:
        assert await asyncio.to_thread(lookup.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert q.state(job) == "unknown"
    finally:
        release.set()
    assert await asyncio.to_thread(closed.wait, 3)
    issue.create_comment.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, False, -1, 2**63, {"id": 1}])
async def test_invalid_broker_receipt_does_not_strand_a_claim(invalid: Any) -> None:
    q, job = DeliveryQueue(), _job()
    q.admit("invalid-receipt", job)
    work = q.claim()
    assert work is not None
    authority = Authority()
    authority.publish = Mock(return_value=invalid)
    await GitHubWorker(q, authority, Provider()).handle(work)
    assert q.state(job) == "unknown"
    assert not q.claim()


def _send(
    client: TestClient,
    payload: dict[str, Any],
    identifier: str,
    secret: bytes = b"fixture",
) -> Any:
    data = json.dumps(payload).encode()
    return client.post(
        PATH,
        content=data,
        headers={
            "X-GitHub-Event": "issue_comment",
            "X-GitHub-Delivery": identifier,
            "X-Hub-Signature-256": "sha256="
            + hmac.new(secret, data, hashlib.sha256).hexdigest(),
        },
    )


def test_route_authenticates_and_commits_before_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.state.core = object()
    app.include_router(router)
    queue = DeliveryQueue()
    payload = _payload()
    with TestClient(app) as client:
        assert _send(client, payload, "event", b"bad").status_code == 401
        assert _send(client, payload, "event").status_code == 503
        app.state.github_worker = GitHubWorker(queue, Authority(), Provider())
        app.state.github_task = SimpleNamespace(done=lambda: False)
        bad = {**payload, "installation": {"id": 91}}
        assert _send(client, bad, "event").status_code == 403
        assert _send(client, {**payload, "comment": []}, "event").status_code == 400
        assert _send(client, payload, "event").status_code == 202
        assert DeliveryQueue().state(_job()) == "queued"
        assert _send(client, payload, "event-2").status_code == 409
        assert _send(client, _payload(comment=20), "event").status_code == 409
        monkeypatch.setattr(queue, "admit", Mock(side_effect=sqlite3.OperationalError))
        assert _send(client, _payload(comment=21), "event-3").status_code == 503


@pytest.mark.asyncio
async def test_app_lifecycle_drains_an_existing_job_and_joins() -> None:
    q = DeliveryQueue()
    job = _job()
    q.admit("orphaned", job)
    app = FastAPI()
    app.state.github_authority = Authority()
    core = SimpleNamespace(api_client=Provider())
    await start_github_worker(app, core)
    task = app.state.github_task
    try:
        async with asyncio.timeout(5):
            while q.state(job) == "queued" or q.state(job) in {"running", "publishing"}:
                await asyncio.sleep(0.01)
        assert q.state(job) == "complete"
    finally:
        await stop_github_worker(app)
    assert task.done() and app.state.github_worker is None


@pytest.mark.asyncio
async def test_fix_needs_per_run_authority_and_reports_verified_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = make_repo(tmp_path, monkeypatch)
    job = _job("@Penguin fix")
    subject = AuthorizedSubject(job.key, "Issue", "body", "@Penguin fix")
    grant = replace(
        r.grant, requester=job.actor, session_id=job.session, contribution_id=job.key
    )
    r.broker.grant = grant
    authorize = r.broker.authorize
    r.broker.authorize = lambda g, op: g == grant if op == "fix" else authorize(g, op)
    runner = SimpleNamespace(
        execute=AsyncMock(
            return_value={
                "validated": True,
                "checks": [{"passed": True}],
                "changed_files": ["note.txt"],
            }
        )
    )
    fixes = SimpleNamespace(
        prepare=AsyncMock(return_value=FixExecution(grant, r.broker, runner))
    )
    with pytest.raises(PermissionError):
        await answer_command(replace(job, actor="someone-else"), subject, None, fixes)
    runner.execute.assert_not_called()
    response = await answer_command(job, subject, None, fixes)
    assert "Verified draft" in response and "/pull/88" in response
    assert r.broker.effects == ["push", "draft"]
