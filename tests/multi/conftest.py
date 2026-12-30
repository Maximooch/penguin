"""Local agent runtime with durable sessions and deterministic provider calls."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime import agent_lifecycle
from penguin.core_runtime.agent_lifecycle_facade import AgentLifecycleCoreFacade
from penguin.llm.model_config import ModelConfig
from penguin.system.conversation_manager import ConversationManager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


def _make_core(tmp_path: Path) -> AgentLifecycleCoreFacade:
    """Create independent model, session and tool services for a single core."""
    core = AgentLifecycleCoreFacade()
    core.config = SimpleNamespace(agent_personas={}, model_configs={})
    core.model_config = ModelConfig(model="fake", provider="openai")
    core.conversation_manager = ConversationManager(
        model_config=core.model_config,
        workspace_path=tmp_path,
        checkpoint_config=SimpleNamespace(enabled=False),
        auto_save_interval=0,
    )
    core.tool_manager = ToolManager(
        {"workspace_path": str(tmp_path)}, lambda *_: None, fast_startup=True
    )
    core.tool_manager.set_core(core)
    core.emit_ui_event = AsyncMock()
    core.project_manager = Mock()
    core.runtime_config = SimpleNamespace()
    core.publish_sub_agent_session_created = AsyncMock(return_value=None)
    core.run_agent_prompt_in_session = AsyncMock(
        return_value={"assistant_response": "ok"}
    )

    agents = {}
    core.engine = SimpleNamespace(
        agents=agents,
        get_agent=agents.get,
        register_agent=lambda **kw: agents.update({kw["agent_id"]: kw}),
        unregister_agent=lambda agent_id: agents.pop(agent_id, None),
    )
    return core


@pytest.fixture
def core_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], AgentLifecycleCoreFacade]]:
    """Model independent process starts against the same workspace."""
    monkeypatch.setattr(agent_lifecycle, "APIClient", Mock())
    instances = []

    def create() -> AgentLifecycleCoreFacade:
        instance = _make_core(tmp_path)
        instances.append(instance)
        return instance

    with execution_context_scope(
        ExecutionContext(session_id="parent-chat", agent_id="default")
    ):
        try:
            yield create
        finally:
            for instance in instances:
                stores = instance.conversation_manager.agent_session_managers
                for child_store in set(stores.values()):
                    child_store.close()


@pytest.fixture
def core(
    core_factory: Callable[[], AgentLifecycleCoreFacade],
) -> AgentLifecycleCoreFacade:
    """Use real session and policy management with a local provider double."""
    return core_factory()
