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
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[AgentLifecycleCoreFacade]:
    """Use real session and policy management with a local provider double."""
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
    monkeypatch.setattr(agent_lifecycle, "APIClient", Mock())

    agents = {}
    core.engine = SimpleNamespace(
        agents=agents,
        get_agent=agents.get,
        register_agent=lambda **kw: agents.update({kw["agent_id"]: kw}),
        unregister_agent=lambda agent_id: agents.pop(agent_id, None),
    )
    with execution_context_scope(
        ExecutionContext(session_id="parent-chat", agent_id="default")
    ):
        try:
            yield core
        finally:
            for store in set(core.conversation_manager.agent_session_managers.values()):
                store.close()
