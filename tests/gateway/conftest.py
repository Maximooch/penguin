"""Offline gateway collaborators. No real provider or user configuration."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.cli.events import EventBus as UIEvents
from penguin.gateway.dispatch import Dispatcher
from penguin.project.storage import ProjectStorage
from penguin.runtime.runs import Runs
from penguin.system.bootstrap import WorkspaceBootstrap
from penguin.system.execution_context import get_current_execution_context
from penguin.system.message_bus import MessageBus
from penguin.system.session_manager import SessionManager
from penguin.utils.events import EventBus

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use a separate user, daemon home, project, credential cache and workspace."""
    project = tmp_path / "checkout"
    (project / ".penguin" / "workspace" / "agents").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(home))
    for key in ("PENGUIN_CWD", "PENGUIN_PROJECT_ROOT"):
        monkeypatch.setenv(key, str(project))
    for key in (
        "PENGUIN_CONFIG_PATH",
        "PENGUIN_PUBLIC_ENDPOINTS",
        "PENGUIN_API_KEY",
        "PENGUIN_WEBHOOK_KEY",
        "PENGUIN_TOOL_ENVIRONMENT",
        "LINK_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(tmp_path / "daemon"))
    monkeypatch.delenv("PENGUIN_DAEMON_LAUNCH_ID", raising=False)
    monkeypatch.setenv("PENGUIN_LOCAL_AUTH_CACHE_DIR", str(tmp_path / "auth"))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_AUTH_STARTUP_TOKEN", "temporary-startup-token")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "temporary-session-secret")
    monkeypatch.setenv("PENGUIN_NO_SETUP", "1")
    monkeypatch.setenv("PENGUIN_API_KEYS", "operator-test-key")
    monkeypatch.setattr(EventBus, "_instance", EventBus())
    monkeypatch.setattr(MessageBus, "_instance", MessageBus())
    return project


@pytest.fixture
def core(project: Path, tmp_path: Path) -> Any:
    """Minimal runtime with real request scoping and a real temporary session store."""

    async def respond(**kwargs: Any) -> dict[str, str]:
        scope = get_current_execution_context()
        assert scope and scope.session_id == kwargs["conversation_id"]
        assert scope.agent_id == kwargs["agent_id"]
        return {"assistant_response": "Reply to " + kwargs["input_data"]["text"]}

    agent = SimpleNamespace(api_client=object())
    manager = SessionManager(tmp_path / "conversations", auto_save_interval=0)
    storage = ProjectStorage(tmp_path / "projects.db")
    return SimpleNamespace(
        config=SimpleNamespace(workspace_path=tmp_path),
        engine=SimpleNamespace(
            get_agent=lambda name: agent if name in {"default", "qa"} else None,
            list_agents=lambda: ["default", "qa"],
        ),
        api_client=agent.api_client,
        event_bus=UIEvents(),
        process=AsyncMock(side_effect=respond),
        conversation_manager=SimpleNamespace(
            session_manager=manager,
            skill_manager=None,
            bootstrap=WorkspaceBootstrap(project),
            list_all_conversations=lambda **kw: manager.list_sessions(),
        ),
        project_manager=SimpleNamespace(
            storage=storage,
            runs=Runs(storage),
            list_tasks=Mock(return_value=[]),
            list_projects=Mock(return_value=[]),
        ),
        tool_manager=SimpleNamespace(
            get_tools=lambda: [], permission_enforcer=object()
        ),
    )


@pytest.fixture
def dispatcher(core: Any, project: Path) -> Dispatcher:
    """Connect the fake provider to a real dispatcher and MessageBus."""
    return Dispatcher(core, project, MessageBus.get_instance())
