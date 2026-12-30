"""Authenticated, in-process browser telemetry. No browser, daemon or network."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.security.approval_owner import approval_owner_scope
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools import browser_backend, browser_observations
from penguin.tools.browser_harness_tools import BrowserHarnessAdapter
from penguin.tools.tool_manager import ToolManager
from penguin.web import routes
from penguin.web.browser_routes import browser_router
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware

_A = {"X-API-Key": "synthetic-key-1"}
_B = {"X-API-Key": "synthetic-key-2"}
_PATH = "/api/v1/browser/status"
_SCOPE = {"session_id": "session-1", "agent_id": "agent-1"}


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for name in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "synthetic-key-1,synthetic-key-2")
    monkeypatch.setenv("PENGUIN_JWT_SECRET", "x" * 48)
    monkeypatch.setenv("LINK_API_KEY", "synthetic-link")
    monkeypatch.delenv("PENGUIN_SESSION_SECRET", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.setattr(browser_backend, "supports_harness", lambda: True)
    monkeypatch.setattr(browser_backend, "_package_path", lambda _: "/private-package")
    settings = AuthConfig()
    manager = ToolManager(
        {
            "browser": {
                "harness": {
                    "ownership_path": str(tmp_path / "private-ownership.json"),
                    "cdp_ws": "ws://127.0.0.1:9222/private-debugging",
                }
            }
        },
        lambda *_: None,
        fast_startup=True,
    )
    manager.agent_policies.register(
        "agent-1", default_tools=["browser_status", "browser_cleanup"]
    )
    core = SimpleNamespace(tool_manager=manager)
    actions: list[str] = []

    def ensure(name: str, **_kwargs: Any) -> None:
        actions.append(name)

    def page_info() -> dict[str, str]:
        return {"title": "private-title", "url": "https://private-page.invalid"}

    def modules(*_args: Any) -> tuple[Any, Any]:
        return (
            SimpleNamespace(ensure_daemon=ensure),
            SimpleNamespace(page_info=page_info),
        )

    monkeypatch.setattr(BrowserHarnessAdapter, "_load_modules", modules)
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=settings)
    app.dependency_overrides[routes.get_core] = lambda: core
    app.include_router(browser_router)
    app.include_router(routes.router)

    @app.post("/test-observe")
    async def observe(session: str = "session-1", sync: bool = False) -> dict[str, str]:
        with execution_context_scope(
            ExecutionContext(session_id=session, agent_id="agent-1")
        ):
            if sync:
                result = manager.execute_tool("browser_status", {})
            else:
                result = await manager.execute_tool_async("browser_status", {})
        assert isinstance(result, dict) and result["connected"] is True
        return {"bu_name": result["identity"]["bu_name"]}

    client = TestClient(app, base_url="https://testserver")
    return SimpleNamespace(
        manager=manager,
        client=client,
        settings=settings,
        actions=actions,
        core=core,
    )


def test_setup_is_passive_and_requires_local_authentication(
    api: SimpleNamespace,
) -> None:
    client = api.client
    assert client.get(_PATH).status_code == 401
    assert client.get(_PATH, headers={"X-API-Key": "synthetic-link"}).status_code == 403
    response = client.get(_PATH, headers=_A)
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert response.json()["selected_backend"] == "browser-harness"
    assert response.json()["connection_state"] == "not_checked"
    assert response.json()["observed_at"] is None
    assert response.json()["session_id"] is None
    assert "private" not in response.text
    assert client.get(_PATH, params=_SCOPE, headers=_A).status_code == 404
    assert (
        client.get(_PATH, params={"agent_id": "agent-1"}, headers=_A).status_code == 422
    )
    assert not api.actions
    api.settings.auth_enabled = False
    assert client.get(_PATH, headers=_A).status_code == 403


def test_last_observation_never_leaks_profile_or_page_data(
    api: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = api.client
    with caplog.at_level(logging.INFO):
        name = client.post("/test-observe", headers=_A).json()["bu_name"]
    assert "private-title" not in caplog.text and "private-page" not in caplog.text
    response = client.get(_PATH, headers=_A)
    data = response.json()
    assert data["bu_name"] == name
    assert data["connection_state"] == "connected"
    assert data["observed_at"] and data["observed_backend"] == "browser-harness"
    assert data["session_id"] == "session-1" and data["agent_id"] == "agent-1"
    for secret in ("private-", "synthetic-key-1", "ownership", "env", "page_info"):
        assert secret not in response.text
    assert data == client.get(_PATH, params=_SCOPE, headers=_A).json()
    assert api.actions == [name]


def test_owner_session_and_agent_bindings_are_independent(api: SimpleNamespace) -> None:
    client = api.client
    first = client.post("/test-observe", headers=_A).json()["bu_name"]
    assert client.get(_PATH, headers=_B).json()["session_id"] is None
    forged = _B | {"X-Session-ID": "session-1", "BU_NAME": first}
    assert client.get(_PATH, params=_SCOPE, headers=forged).status_code == 404
    for field in _SCOPE:
        params = _SCOPE | {field: "another"}
        assert client.get(_PATH, params=params, headers=_A).status_code == 404
    second = client.post("/test-observe?sync=true", headers=_B).json()["bu_name"]
    assert first != second
    assert client.get(_PATH, params=_SCOPE, headers=_B).json()["bu_name"] == second
    assert client.get(_PATH, headers=_A).json()["bu_name"] == first
    third = client.post("/test-observe?session=session-2", headers=_A).json()["bu_name"]
    assert third not in {first, second}
    assert client.get(_PATH, headers=_A).json()["bu_name"] == third
    assert client.get(_PATH, params=_SCOPE, headers=_A).json()["bu_name"] == first


def test_cookie_and_revocation_follow_current_credentials(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = api.client
    name = client.post("/test-observe", headers=_A).json()["bu_name"]
    client.post(
        "/api/v1/auth/session", json={"token": _A["X-API-Key"]}
    ).raise_for_status()
    assert client.get(_PATH).json()["bu_name"] == name
    assert client.get(_PATH, headers=_B).json()["bu_name"] is None
    monkeypatch.setenv("PENGUIN_API_KEYS", _B["X-API-Key"])
    api.settings.reload_from_env()
    assert client.get(_PATH).status_code == 401
    assert client.get(_PATH, headers=_A).status_code == 401


def test_status_honors_tool_restrictions_and_expires(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = api.client
    monkeypatch.setattr(browser_observations, "_LIFETIME_SECONDS", 0)
    client.post("/test-observe", headers=_A).raise_for_status()
    assert client.get(_PATH, params=_SCOPE, headers=_A).status_code == 404
    policy = api.manager.tool_capability_policy
    api.manager.tool_capability_policy = policy.restrict(frozenset())
    assert client.get(_PATH, headers=_A).status_code == 403
    api.core.tool_manager = None
    assert client.get(_PATH, headers=_A).status_code == 503


def test_registry_rejects_unbound_scope_and_arbitrary_result_fields(
    api: SimpleNamespace,
) -> None:
    observations = api.manager.browser_observations
    output = {"connected": True, "identity": {"bu_name": "private-claim"}}
    with approval_owner_scope("synthetic-owner"):
        observations.record("browser_status", _SCOPE, output)
        assert observations.latest() is None
        with execution_context_scope(ExecutionContext(**_SCOPE)):
            observations.record(
                "browser_status", _SCOPE | {"session_id": "another"}, output
            )
            assert observations.latest() is None
            observations.record("browser_status", _SCOPE, output)
            assert "private-claim" not in str(observations.latest())
            observations.record(
                "browser_status", _SCOPE, {"connection_state": "private-secret"}
            )
            assert observations.latest().state == "connected"
            observations.record("browser_cleanup", _SCOPE, {"would_cleanup": True})
            assert observations.latest().state == "connected"
            observations.record("browser_cleanup", _SCOPE, {"removed_record": True})
            assert observations.latest().state == "stopped"


def test_authenticated_cleanup_cannot_steer_to_another_daemon(tmp_path: Path) -> None:
    with approval_owner_scope("authenticated"):
        adapter = BrowserHarnessAdapter(
            {"name": "trusted", "ownership_path": str(tmp_path / "owned.json")}, _SCOPE
        )
        for fields in ({"name": "other"}, {"force": True}, {"owned_only": False}):
            response = adapter.cleanup(**fields)
            assert "Cleanup requires" in response["error"]
    assert "authenticated" not in adapter.name
    assert adapter._base_env()["BU_NAME"] == adapter.name


def test_registry_evicts_old_records_and_honors_agent_revocation(
    api: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_observations, "_MAX_OBSERVATIONS", 1)
    client = api.client
    client.post("/test-observe", headers=_A).raise_for_status()
    client.post("/test-observe?session=new", headers=_A).raise_for_status()
    assert client.get(_PATH, params=_SCOPE, headers=_A).status_code == 404
    assert client.get(_PATH, headers=_A).json()["session_id"] == "new"
    api.manager.agent_policies.register("agent-1", default_tools=[])
    assert client.get(_PATH, headers=_A).json()["session_id"] is None


@pytest.mark.parametrize(
    ("action", "payload", "state", "hint"),
    [
        (
            "browser_status",
            {"connection_state": "debugging_denied"},
            "debugging_denied",
            "chrome://",
        ),
        (
            "browser_status",
            {"connection_state": "identity_mismatch"},
            "identity_mismatch",
            "BU_NAME",
        ),
        ("browser_open_tab", {"timed_out": True}, "timeout", "Inspect"),
        ("browser_cleanup", {"removed_record": True}, "stopped", "reconnect"),
    ],
)
def test_passive_hints_are_allowlisted(
    api: SimpleNamespace, action: str, payload: dict[str, Any], state: str, hint: str
) -> None:
    from penguin.web.services.browser_status import browser_status

    with (
        approval_owner_scope("local"),
        execution_context_scope(ExecutionContext(**_SCOPE)),
    ):
        api.manager.browser_observations.record(
            action, _SCOPE, {**payload, "hint": "private-message"}
        )
        response = browser_status(api.manager, "session", None, None)
    assert response["connection_state"] == state
    assert hint in response["hint"]
    assert "private-" not in str(response)


def test_dashboard_refresh_is_explicit_and_discards_private_state() -> None:
    path = Path(__file__).parents[2] / "penguin" / "web" / "static" / "dashboard.html"
    page = path.read_text(encoding="utf-8")
    assert page.count(_PATH) == 1
    assert '@click="refreshBrowserStatus"' in page
    assert "browserRequest?.abort()" in page
    logout = page.split("const setAuthRequired =", 1)[1].split(
        "const parseAuthError", 1
    )[0]
    assert "browserStatus.value = null" in logout
    panel = page.split('id="browser-title"', 1)[1].split("</section>", 1)[0]
    for key in ("selected_backend", "session_id", "agent_id", "bu_name", "hint"):
        assert f"browserStatus.{key}" in panel
    assert "v-html" not in panel
