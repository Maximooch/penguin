"""No-network CLI to authenticated HTTP to durable prompt state contracts."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.cli import entrypoint
from penguin.prompt.controls import PromptSettings, prompt_options
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.prompt_routes import prompt_router
from penguin.web.routes import get_core
from tests.prompt.test_prompt_controls import core_at

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_SECRET = "private-api-credential-for-tests"
_HEADERS = {"X-API-Key": _SECRET}


def _server(root: Path) -> tuple[TestClient, Any]:
    core = core_at(root)
    config = AuthConfig()
    config.auth_enabled = True
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=config)
    app.include_router(prompt_router)
    app.dependency_overrides[get_core] = lambda: core
    return TestClient(app), core


@pytest.fixture
def service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, str]]:
    monkeypatch.setenv("PENGUIN_API_KEYS", _SECRET + ",second-key")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "unit-test-only-stable-session-key")
    monkeypatch.setenv("LINK_API_KEY", "private-link-service")
    monkeypatch.delenv("PENGUIN_A2A_API_KEY", raising=False)
    monkeypatch.delenv("PENGUIN_PUBLIC_ENDPOINTS", raising=False)
    monkeypatch.delenv("PENGUIN_AUTH_STARTUP_TOKEN", raising=False)
    monkeypatch.setenv("PENGUIN_AUTH_API_KEY", _SECRET)
    server, core = _server(tmp_path)
    session = core.conversation_manager.session_manager.create_session()
    with server:
        yield server, session.id


def test_http_ownership_reconnect_optimistic_update_and_schema(
    service: tuple[TestClient, str],
    tmp_path: Path,
) -> None:
    client, sid = service
    path = f"/api/v1/session/{sid}/prompt"
    assert client.get(path).status_code == 401
    assert client.get(
        path, headers={"X-API-Key": "private-link-service"}
    ).status_code in {401, 403}
    assert client.get(path + "?agent_id=unknown", headers=_HEADERS).status_code == 404
    assert (
        client.get("/api/v1/session/nonexistent/prompt", headers=_HEADERS).status_code
        == 404
    )
    assert client.get(
        "/api/v1/prompt/options", headers=_HEADERS
    ).json() == prompt_options().model_dump(mode="json")
    response = client.get(path, headers=_HEADERS)
    assert response.status_code == 200
    assert _SECRET not in response.text and "instruction" not in response.text
    original = PromptSettings.model_validate(response.json())
    data = {
        "expected_revision": original.revision,
        "changes": {"work_mode": "review", "quality_overlays": ["rigorous"]},
    }
    for invalid in (
        {"changes": data["changes"]},
        {**data, "owner": "other"},
        {**data, "changes": {"quality_overlays": ["unknown"]}},
        {**data, "changes": {"permission_mode": "full"}},
        {**data, "changes": {"personality_overlay": "untrusted"}},
        {**data, "changes": {"work_mode": "test"}},
    ):
        assert client.patch(path, headers=_HEADERS, json=invalid).status_code == 422
    updated = client.patch(path, headers=_HEADERS, json=data)
    assert updated.status_code == 200
    assert original.revision != updated.json()["revision"]
    assert updated.json()["dimensions"]["quality_overlays"] == ["rigorous"]
    assert client.patch(path, headers=_HEADERS, json=data).status_code == 409
    assert client.get(path, headers=_HEADERS).json() == updated.json()
    other = client.get(path, headers={"X-API-Key": "second-key"}).json()
    assert other["dimensions"] == original.dimensions.model_dump(mode="json")
    assert other["revision"] != original.revision
    server, core = _server(tmp_path)
    with server:
        assert server.get(path, headers=_HEADERS).json() == updated.json()
        assert core.conversation_manager.session_manager.current_session is None


def test_disabled_or_bypassed_auth_never_publishes_settings(
    service: tuple[TestClient, str],
) -> None:
    _, sid = service
    app = FastAPI()
    app.include_router(prompt_router)
    with TestClient(app) as client:
        assert client.get("/api/v1/prompt/options").status_code == 403
        assert client.get(f"/api/v1/session/{sid}/prompt").status_code == 403


@pytest.fixture
def transport(
    service: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch
) -> list[httpx.Request]:
    client, _ = service
    real = httpx.Client
    requests = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == _SECRET
        assert request.url.host in {"127.0.0.1", "::1"}
        requests.append(request)
        result = client.request(
            request.method,
            request.url.raw_path.decode("ascii"),
            headers={
                "X-API-Key": request.headers["X-API-Key"],
                "Content-Type": "application/json",
            },
            content=request.content,
        )
        return httpx.Response(result.status_code, content=result.content)

    def create(**kwargs: Any) -> httpx.Client:
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return real(**kwargs, transport=httpx.MockTransport(dispatch))

    monkeypatch.setattr("penguin.cli.prompt_controls.httpx.Client", create)
    return requests


def test_cli_uses_http_contract_and_changes_only_specified_dimensions(
    service: tuple[TestClient, str],
    transport: list[httpx.Request],
    capsys: pytest.CaptureFixture[str],
) -> None:
    server, sid = service
    assert entrypoint._routes_to_cli(["prompt", "get", sid])
    assert (
        entrypoint.main_cli(["prompt", "options", "--url", "http://localhost:8080"])
        == 0
    )
    assert json.loads(capsys.readouterr().out) == prompt_options().model_dump(
        mode="json"
    )
    assert transport[-1].url.port == 8080
    assert entrypoint.main_cli(["prompt", "get", sid]) == 0
    old = json.loads(capsys.readouterr().out)
    assert (
        entrypoint.main_cli(
            [
                "prompt",
                "set",
                sid,
                "--work-mode",
                "review",
                "--overlay",
                "product",
                "--overlay",
                "rigorous",
                "--personality",
                "minimal",
                "--response-style",
                "json_guided",
                "--if-revision",
                old["revision"],
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert _SECRET not in output
    assert transport[-1].method == "PATCH"
    updated = json.loads(output)
    assert updated["dimensions"] == {
        "work_mode": "review",
        "quality_overlays": ["product", "rigorous"],
        "response_style": "json_guided",
        "personality_profile": "minimal",
    }
    assert entrypoint.main_cli(["prompt", "set", sid, "--clear-overlays"]) == 0
    assert [request.method for request in transport[-2:]] == ["GET", "PATCH"]
    cleared = json.loads(capsys.readouterr().out)
    assert cleared["dimensions"] == {**updated["dimensions"], "quality_overlays": []}
    assert (
        server.get(f"/api/v1/session/{sid}/prompt", headers=_HEADERS).json() == cleared
    )
    assert (
        entrypoint.main_cli(
            [
                "prompt",
                "set",
                sid,
                "--work-mode",
                "chat",
                "--if-revision",
                old["revision"],
            ]
        )
        == 1
    )
    result = capsys.readouterr()
    assert "changed" in result.err and _SECRET not in result.err
    assert not result.out
    assert (
        server.get(f"/api/v1/session/{sid}/prompt", headers=_HEADERS).json() == cleared
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["options", "--url", "https://example.test:9000"],
        ["options", "--url", "http://localhost.evil:9000"],
        ["options", "--url", "http://user:pass@127.0.0.1:9000"],
        ["options", "--url", "http://127.0.0.1:9000/x"],
        ["options", "--url", "http://127.0.0.1:9000/?target=elsewhere"],
        ["options", "--url", "http://127.0.0.1:invalid"],
        ["get", "../private"],
        ["get", "valid", "--agent", "agent/path"],
        ["set", "valid", "--work-mode", "test"],
        ["set", "valid"],
    ],
)
def test_invalid_input_makes_no_request(
    transport: list[httpx.Request], argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert entrypoint.main_cli(["prompt", *argv]) != 0
    assert not transport
    result = capsys.readouterr()
    assert not result.out and _SECRET not in result.err


def test_no_local_sign_in_never_sends_a_request(
    transport: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PENGUIN_AUTH_API_KEY")
    assert entrypoint.main_cli(["prompt", "options"]) == 1
    assert not transport
    result = capsys.readouterr()
    assert "local sign-in" in result.err and _SECRET not in result.err


@pytest.mark.parametrize("status", [200, 302, 403, 500])
def test_cli_never_follows_redirects_or_prints_arbitrary_response_text(
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real = httpx.Client
    observed = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        return httpx.Response(
            status,
            headers={"Location": "https://example.test"},
            text=_SECRET,
        )

    monkeypatch.setenv("PENGUIN_AUTH_API_KEY", _SECRET)
    monkeypatch.setattr(
        "penguin.cli.prompt_controls.httpx.Client",
        lambda **kwargs: real(**kwargs, transport=httpx.MockTransport(dispatch)),
    )
    assert entrypoint.main_cli(["prompt", "options"]) != 0
    assert len(observed) == 1 and observed[0].url.host == "127.0.0.1"
    output = capsys.readouterr()
    assert not output.out and _SECRET not in output.err
