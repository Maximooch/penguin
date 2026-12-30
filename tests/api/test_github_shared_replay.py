"""Independent durable queues coordinating through real Lua in an in-memory fake."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.web.integrations.github_webhook import parse_delivery, router
from penguin.web.services import web_redis
from penguin.web.services.github_delivery import AdmissionFull, Delivery, DeliveryQueue
from penguin.web.services.web_admission import AdmissionUnavailable
from tests.api.test_github_durable_delivery import _payload, _send
from tests.contribution_fixtures import SLUG

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytest.importorskip("lupa", reason="Install the redis-test extra for offline Lua tests")
fakeredis = pytest.importorskip("fakeredis")
redis = pytest.importorskip("redis")


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    for name in list(os.environ):
        if name.startswith("PENGUIN_WEB_REDIS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PENGUIN_WEB_REDIS_URL", "redis://localhost")
    monkeypatch.setenv("PENGUIN_WEB_REDIS_SCOPE", "deployment-1")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "fixture")
    monkeypatch.setenv("GITHUB_REPOSITORY", SLUG)
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", "6")
    monkeypatch.setenv("PENGUIN_GITHUB_REPOSITORY_ID", "42")
    monkeypatch.setenv("PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS", "60")
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        web_redis, "_connect", lambda _: fakeredis.FakeRedis(server=server)
    )
    inspector = fakeredis.FakeRedis(server=server)
    yield inspector
    inspector.close()


def _job() -> Delivery:
    job = parse_delivery("issue_comment", _payload())
    assert job is not None
    return job


@pytest.mark.parametrize("vary", ["delivery", "operation", "neither"])
def test_only_one_host_can_commit_either_identity(
    shared: Any, tmp_path: Path, vary: str
) -> None:
    queues = [DeliveryQueue(tmp_path / f"host-{i}" / "queue.db") for i in range(8)]
    job = _job()

    def submit(index: int) -> bool:
        identifier = f"private-event-{index if vary == 'delivery' else 'same'}"
        action = replace(job, comment_id=100 + index) if vary == "operation" else job
        return queues[index].admit(identifier, action)

    with ThreadPoolExecutor(max_workers=8) as workers:
        assert sum(workers.map(submit, range(8))) == 1
    assert sum(queue.claim() is not None for queue in queues) == 1
    keys = list(shared.scan_iter())
    assert len(keys) == 2
    for key in keys:
        assert shared.ttl(key) == -1
        value = shared.get(key)
        assert len(value) == 64
        for private in ("private-event", job.repository, job.actor, "deployment-1"):
            assert private.encode() not in key + value
    for queue in queues:
        queue.close()


def test_ignored_deliveries_expire_and_scopes_do_not_collide(
    shared: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = DeliveryQueue(tmp_path / "first.db")
    second = DeliveryQueue(tmp_path / "second.db")
    assert first.admit("ping", None)
    assert not second.admit("ping", None)
    [key] = shared.keys()
    assert 0 < shared.ttl(key) <= 60
    shared.delete(key)
    assert second.admit("ping", None)
    assert first.admit("delivery", _job())
    monkeypatch.setenv("PENGUIN_WEB_REDIS_SCOPE", "deployment-2")
    elsewhere = DeliveryQueue(tmp_path / "different-deployment.db")
    assert elsewhere.admit("delivery", _job())
    assert elsewhere.admit("ping", None)


@pytest.mark.parametrize("failure", ["lost_reply", "local_commit"])
def test_only_original_queue_can_finish_uncertain_acceptance_after_restart(
    shared: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    source = tmp_path / "first.db"
    first = DeliveryQueue(source)
    other = DeliveryQueue(tmp_path / "other.db")
    job = _job()
    if failure == "lost_reply":
        assert first._redis is not None
        client = first._redis._client()
        execute = client.eval

        def lost(*args: Any) -> None:
            assert execute(*args) == 1
            raise redis.exceptions.TimeoutError("ambiguous response")

        monkeypatch.setattr(client, "eval", lost)
        error = AdmissionUnavailable
    else:
        writer = first._write

        @contextmanager
        def fail_before_commit() -> Iterator[sqlite3.Connection]:
            with writer() as db:
                yield db
                raise sqlite3.OperationalError("failed before SQLite commit")

        monkeypatch.setattr(first, "_write", fail_before_commit)
        error = sqlite3.OperationalError
    with pytest.raises(error):
        first.admit("original", job)
    assert len(shared.keys()) == 2
    first.close()
    assert not other.admit("original", job)
    retry = DeliveryQueue(source)
    assert retry.state(job) is None and other.state(job) is None
    assert not retry.admit("changed-id", job)
    assert not retry.admit("original", replace(job, body_hash="a" * 64))
    assert retry.admit("original", job)
    assert not retry.admit("original", job)
    assert retry.claim() and retry.claim() is None and other.claim() is None


def test_capacity_or_invalid_ids_do_not_consume_remote_reservations(
    shared: Any, tmp_path: Path
) -> None:
    full = DeliveryQueue(tmp_path / "full.db", capacity=0)
    with pytest.raises(AdmissionFull):
        full.admit("one", _job())
    with pytest.raises(ValueError):
        full.admit("../invalid", None)
    assert shared.dbsize() == 0
    assert DeliveryQueue(tmp_path / "available.db").admit("one", _job())


def _app(queue: DeliveryQueue) -> FastAPI:
    app = FastAPI()
    app.state.core = object()
    app.include_router(router)
    app.state.github_worker = SimpleNamespace(queue=queue, stopping=False, wake=Mock())
    app.state.github_task = SimpleNamespace(done=lambda: False)
    return app


def test_unavailable_redis_never_wakes_the_worker_or_discloses_credentials(
    shared: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = DeliveryQueue(tmp_path / "first.db")
    app = _app(queue)
    secret = "private-store-test-secret"
    assert queue._redis is not None
    command = Mock(side_effect=redis.exceptions.ConnectionError(secret))
    caplog.set_level(logging.INFO)
    with monkeypatch.context() as m, TestClient(app) as client:
        m.setattr(queue._redis._client(), "eval", command)
        assert _send(client, _payload(), "id", b"bad").status_code == 401
        bad = {**_payload(), "installation": {"id": 17}}
        assert _send(client, bad, "id").status_code == 403
        command.assert_not_called()
        reply = _send(client, _payload(), "id")
        assert reply.status_code == 503
        assert command.call_count == 1
        assert secret not in reply.text + caplog.text
        assert "private-store" not in json.dumps(command.call_args.args)
        app.state.github_worker.wake.set.assert_not_called()
        assert queue.claim() is None
    with TestClient(app) as client:
        assert _send(client, _payload(), "id").status_code == 202
        app.state.github_worker.wake.set.assert_called_once()
    second = _app(DeliveryQueue(tmp_path / "other.db"))
    with TestClient(second) as client:
        assert _send(client, _payload(), "id2").status_code == 409
        second.state.github_worker.wake.set.assert_not_called()
        assert second.state.github_worker.queue.claim() is None


def test_end_of_worker_close_releases_the_shared_connection(
    shared: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = DeliveryQueue(tmp_path / "first.db")
    assert queue.admit("one", _job())
    assert queue._redis is not None
    close = Mock()
    monkeypatch.setattr(queue._redis._client(), "close", close)
    queue.close()
    queue.close()
    close.assert_called_once()
