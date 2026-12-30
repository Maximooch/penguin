from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.web.integrations.github_webhook import (
    router as github_router,
)
from penguin.web.services.github_delivery import DeliveryQueue

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def clear_webhook_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS", raising=False)
    monkeypatch.setattr(
        "penguin.web.services.github_delivery.get_user_config_path",
        lambda: tmp_path / "config.yml",
    )


@pytest.fixture
def webhook_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "super-secret")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    app = FastAPI()
    app.state.core = SimpleNamespace()
    app.include_router(github_router)
    with TestClient(app) as client:
        yield client


def _signature(secret: str, payload: bytes) -> str:
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _payload_bytes() -> bytes:
    return json.dumps(
        {
            "repository": {"full_name": "owner/repo"},
            "action": "opened",
            "pull_request": {"number": 7},
        }
    ).encode("utf-8")


def test_remember_github_delivery_rejects_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS", "60")

    with pytest.raises(ValueError):
        DeliveryQueue().admit("", None, now=100.0)
    assert DeliveryQueue().admit("delivery-1", None, now=100.0) is True
    assert DeliveryQueue().admit("delivery-1", None, now=120.0) is False
    assert DeliveryQueue().admit("delivery-1", None, now=161.0) is True


def test_github_webhook_rejects_duplicate_delivery(webhook_client: TestClient) -> None:
    payload = _payload_bytes()
    headers = {
        "X-Hub-Signature-256": _signature("super-secret", payload),
        "X-GitHub-Event": "ping",
        "X-GitHub-Delivery": "delivery-1",
        "Content-Type": "application/json",
    }

    first = webhook_client.post(
        "/api/v1/integrations/github/webhook",
        content=payload,
        headers=headers,
    )
    second = webhook_client.post(
        "/api/v1/integrations/github/webhook",
        content=payload,
        headers=headers,
    )

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"] == "Duplicate delivery"


def test_github_webhook_requires_delivery_id(webhook_client: TestClient) -> None:
    payload = _payload_bytes()
    headers = {
        "X-Hub-Signature-256": _signature("super-secret", payload),
        "X-GitHub-Event": "ping",
        "Content-Type": "application/json",
    }

    response = webhook_client.post(
        "/api/v1/integrations/github/webhook",
        content=payload,
        headers=headers,
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Missing delivery id"


def test_github_webhook_transient_failure_does_not_poison_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "super-secret")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    app = FastAPI()
    app.state.core = None
    app.include_router(github_router)
    client = TestClient(app)

    payload = _payload_bytes()
    headers = {
        "X-Hub-Signature-256": _signature("super-secret", payload),
        "X-GitHub-Event": "ping",
        "X-GitHub-Delivery": "delivery-transient",
        "Content-Type": "application/json",
    }

    first = client.post(
        "/api/v1/integrations/github/webhook",
        content=payload,
        headers=headers,
    )
    assert first.status_code == 500

    app.state.core = SimpleNamespace()
    second = client.post(
        "/api/v1/integrations/github/webhook",
        content=payload,
        headers=headers,
    )
    assert second.status_code == 200
