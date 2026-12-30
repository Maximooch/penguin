"""Browser credential exchange and preview without constructing a runtime."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.web import routes
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.services.project_payloads import serialize_task_payload
from penguin.web.services.startup import StartupMiddleware

if TYPE_CHECKING:
    from collections.abc import Iterator

_SESSION = "/api/v1/auth/session"
_LOGOUT = "/api/v1/auth/logout"
_PREVIEW = "/api/v1/specs/parse"
_DOCUMENT = {"content": "# Example\n## Tasks\n- Read-only."}
_LOCAL = "http://127.0.0.1:9000"
_TOKEN = "local-browser-key"


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", _TOKEN)
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "private-browser-session-secret")
    monkeypatch.setenv("LINK_API_KEY", "link-service-key")
    app = FastAPI()
    app.state.auth_config = AuthConfig()
    app.state.startup = SimpleNamespace(
        phase="idle", start=Mock(side_effect=AssertionError("Unexpected runtime start"))
    )
    app.add_middleware(StartupMiddleware, startup=app.state.startup)
    app.add_middleware(AuthenticationMiddleware, config=app.state.auth_config)
    app.include_router(routes.router)
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url=_LOCAL, client=("127.0.0.1", 50000)) as session:
        yield session
    app.state.startup.start.assert_not_called()


@pytest.mark.parametrize("phase", ["idle", "starting", "failed"])
def test_sign_in_and_preview_use_only_credential_state(
    app: FastAPI, client: TestClient, phase: str
) -> None:
    app.state.startup.phase = phase
    assert client.get(_SESSION).status_code == 200
    assert client.post(_PREVIEW, json=_DOCUMENT).status_code == 401
    for key in (_TOKEN, "link-service-key"):
        result = client.post(_PREVIEW, headers={"X-API-Key": key}, json=_DOCUMENT)
        assert result.status_code == 200, result.text
    headers = {"Origin": _LOCAL, "Sec-Fetch-Site": "same-origin"}
    login = client.post(_SESSION, headers=headers, json={"token": _TOKEN})
    assert login.status_code == 200, login.text
    assert login.headers["cache-control"] == "no-store"
    assert "HttpOnly" in login.headers["set-cookie"]
    assert "SameSite=lax" in login.headers["set-cookie"]
    assert _TOKEN not in login.text
    assert client.post(_PREVIEW, json=_DOCUMENT).status_code == 200
    if phase != "idle":
        assert client.get("/api/v1/capabilities").status_code == 503
        assert client.put(_SESSION, json={}).status_code == 503
        assert client.get(_PREVIEW).status_code == 503
    logout = client.post(_LOGOUT, headers=headers)
    assert logout.json() == {"authenticated": False}
    assert "Max-Age=0" in logout.headers["set-cookie"]
    assert logout.headers["cache-control"] == "no-store"
    assert client.post(_PREVIEW, json=_DOCUMENT).status_code == 401


def test_https_default_ports_use_secure_cookies(app: FastAPI) -> None:
    with TestClient(app, base_url="https://penguin.example") as client:
        reply = client.post(
            _SESSION,
            headers={"Origin": "https://penguin.example:443"},
            json={"token": _TOKEN},
        )
        assert reply.status_code == 200
        assert "Secure" in reply.headers["set-cookie"]
        assert "Secure" in client.post(_LOGOUT).headers["set-cookie"]


@pytest.mark.parametrize(
    "headers",
    [
        [("Origin", "null")],
        [("Origin", "https://127.0.0.1:9000")],
        [("Origin", "http://127.0.0.1:9001")],
        [("Origin", "http://malicious@127.0.0.1:9000")],
        [("Origin", _LOCAL + "/unexpected")],
        [("Origin", _LOCAL + "?")],
        [("Origin", _LOCAL), ("Origin", _LOCAL)],
        [("Sec-Fetch-Site", "cross-site")],
        [("Sec-Fetch-Site", "same-site")],
    ],
)
def test_foreign_or_ambiguous_origins_cannot_change_session(
    client: TestClient, headers: list[tuple[str, str]]
) -> None:
    login = client.post(_SESSION, headers=headers, json={"token": _TOKEN})
    assert login.status_code == 403
    assert not client.cookies
    assert client.post(_SESSION, json={"token": _TOKEN}).status_code == 200
    assert client.post(_LOGOUT, headers=headers).status_code == 403
    assert client.post(_PREVIEW, json=_DOCUMENT).status_code == 200


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ('{"token":"sensitive-value","token":"secret"}', 400),
        ('{"token":"sensitive-value"', 400),
        ('{"token":"sensitive-value","extra":true}', 422),
        ('{"token":{"key":"sensitive-value"}}', 422),
        ('{"token":"sensitive-value"}', 401),
        ('{"token":"sensitive-valueé"}', 401),
        ('{"token":"sensitive-value' + "x" * 4096 + '"}', 413),
    ],
)
def test_credential_errors_do_not_echo_secrets(
    client: TestClient, payload: str, code: int
) -> None:
    response = client.post(
        _SESSION, headers={"Content-Type": "application/json"}, content=payload
    )
    assert response.status_code == code
    assert "sensitive-value" not in response.text
    assert "set-cookie" not in response.headers


def test_only_uncompressed_json_is_accepted(client: TestClient) -> None:
    assert client.post(_SESSION, data={"token": _TOKEN}).status_code == 415
    assert (
        client.post(
            _SESSION, json={"token": _TOKEN}, headers={"Content-Encoding": "gzip"}
        ).status_code
        == 415
    )


def test_task_adapter_without_a_phase_reports_unknown() -> None:
    task = SimpleNamespace(id="task-1", title="Legacy", description="Title only")
    assert serialize_task_payload(task)["phase"] is None
