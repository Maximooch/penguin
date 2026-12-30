"""Authenticated API and fallback command contracts for wall-clock goals."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.core_runtime.goal_authorization import pending_sessions
from penguin.core_runtime.session_goals import GoalValidationError
from penguin.daemon.state import Layout
from penguin.system.state import Session
from penguin.web.services.command_registry import list_opencode_commands
from penguin.web.services.session_goal_command import parse_session_goal_command

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from penguin.system.session_manager import SessionManager
    from penguin.web import routes
    from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware

    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(tmp_path / "daemon"))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("LINK_API_KEY", "timed-link")
    monkeypatch.setenv("PENGUIN_API_KEYS", "timed-local")
    workspace = tmp_path / "workspace"
    store = SessionManager(str(workspace / "conversations"), auto_save_interval=0)
    assert store.save_session(
        Session(id="timed", metadata={"directory": str(workspace.resolve())})
    )
    core = SimpleNamespace(
        config=SimpleNamespace(workspace_path=workspace),
        conversation_manager=SimpleNamespace(
            workspace_path=workspace, session_manager=store
        ),
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_core] = lambda: core
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    with TestClient(app) as client:
        yield SimpleNamespace(
            layout=Layout.for_workspace(workspace),
            client=client,
            link={"X-API-Key": "timed-link"},
            ordinary={"X-API-Key": "timed-local"},
        )
    store.close()


@pytest.mark.parametrize("prefix", ["", "/api/v1"])
def test_goal_pause_resume_and_duration_aliases_are_equivalent(
    runtime: Any,
    prefix: str,
) -> None:
    root = f"{prefix}/session/timed/goal"

    def post(suffix: str = "", body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = runtime.client.post(
            root + suffix, json=body, headers=runtime.ordinary
        )
        assert response.status_code == 200, response.text
        return response.json()["goal"]

    goal = post(body={"objective": "Check changes"})
    assert "time_budget_seconds" not in goal
    assert not list(pending_sessions(runtime.layout))
    timed = post("/time", {"duration": "5h"})
    assert timed["time_budget_seconds"] == 18000
    assert list(pending_sessions(runtime.layout)) == ["timed"]
    assert post("/pause")["status"] == "paused"
    assert not list(pending_sessions(runtime.layout))
    resumed = post("/resume")
    assert resumed["time_budget_deadline"] == timed["time_budget_deadline"]
    assert list(pending_sessions(runtime.layout)) == ["timed"]
    assert post(body={"time_budget_seconds": 60})["time_budget_seconds"] == 60
    assert runtime.client.delete(root, headers=runtime.ordinary).status_code == 200
    assert not list(pending_sessions(runtime.layout))
    missing = runtime.client.post(root + "/resume", headers=runtime.ordinary)
    assert missing.status_code == 404


@pytest.mark.parametrize(
    ("endpoint", "payload"),
    [
        ("/time", {"duration": 12}),
        ("/time", {"duration": "5"}),
        ("/time", {"duration": "0h"}),
        ("/time", {"duration": "5h", "unexpected": True}),
        ("", {"time_budget_seconds": True}),
        ("", {"time_budget_seconds": 1.5}),
        ("", {"time_budget_seconds": 0}),
        ("", {"time_budget_seconds": 60, "status": "active"}),
        (
            "",
            {
                "objective": "Private",
                "display_command": "/goal Private /time 1h",
                "time_budget_seconds": 30,
                "client_message_id": "u1",
            },
        ),
    ],
)
def test_invalid_timing_requests_never_grant_authority(
    runtime: Any, endpoint: str, payload: dict[str, Any]
) -> None:
    response = runtime.client.post(
        "/api/v1/session/timed/goal" + endpoint, headers=runtime.ordinary, json=payload
    )
    assert response.status_code == 422
    assert not list(pending_sessions(runtime.layout))


def test_one_turn_link_authority_cannot_authorize_future_work(runtime: Any) -> None:
    for path in ("/api/v1/session/timed/goal/time", "/session/timed/goal/resume"):
        assert (
            runtime.client.post(
                path, headers=runtime.link, json={"duration": "5h"}
            ).status_code
            == 403
        )
    for text in ("/time 5h", "/goal Test /time 1m", "/247 resume"):
        response = runtime.client.post(
            "/api/v1/chat/message",
            headers=runtime.link,
            json={
                "text": text,
                "session_id": "timed",
                "approval_policy": {"mode": "deny"},
            },
        )
        assert response.status_code == 403 and "durable goal" in response.text
    assert not list(pending_sessions(runtime.layout))


def test_command_registry_and_parser_support_explicit_allowances() -> None:
    commands = {item["name"]: item for item in list_opencode_commands()}
    assert (
        commands["time"]["execution"]["route"]
        == "/api/v1/session/{session_id}/goal/time"
    )
    assert parse_session_goal_command("/time 5h").time_budget_seconds == 18000
    for name in ("/goal", "/247"):
        command = parse_session_goal_command(
            name + " --replace Check benchmarks /time 30m"
        )
        assert command.action == "set" and command.objective == "Check benchmarks"
        assert command.replace and command.time_budget_seconds == 1800
        assert (
            parse_session_goal_command(name + " Check benchmarks").time_budget_seconds
            is None
        )
    for bad in (
        "/time",
        "/time forever",
        "/time 1h later",
        "/goal /time 5m",
        "/goal run /time 3h",
    ):
        with pytest.raises(GoalValidationError):
            parse_session_goal_command(bad)
