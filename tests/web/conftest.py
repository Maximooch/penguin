"""Fixtures for exercising the Link API with a real on-disk session store."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def link_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """Expose a dedicated Link credential and a separate ordinary API key."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from penguin.system.session_manager import SessionManager
    from penguin.web import routes
    from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware

    monkeypatch.setenv("LINK_API_KEY", "link-service-test")
    monkeypatch.setenv("PENGUIN_API_KEYS", "ordinary-test")
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    workspace = tmp_path / "workspace"
    project = tmp_path / "project"
    project.mkdir()
    store = SessionManager(str(workspace / "conversations"), auto_save_interval=0)
    core = SimpleNamespace(
        config=SimpleNamespace(workspace_path=workspace),
        runtime_config=SimpleNamespace(project_root=project, workspace_root=workspace),
        conversation_manager=SimpleNamespace(
            workspace_path=workspace,
            session_manager=store,
            agent_session_managers={"default": store},
        ),
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_core] = lambda: core
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    with TestClient(app) as client:
        yield SimpleNamespace(
            core=core,
            client=client,
            store=store,
            workspace=workspace,
            project=project,
            link={"X-API-Key": "link-service-test"},
            ordinary={"X-API-Key": "ordinary-test"},
        )
    store.close()
