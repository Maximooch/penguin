"""The Engine attributes actual provider attempts to the active child only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from penguin.engine import Engine
from penguin.multi.controller import agent_tree_for
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.state import Session


@pytest.mark.asyncio
async def test_shared_session_attempts_aggregate_only_under_their_child(
    core: Any,
) -> None:
    session = Session(id="shared")
    cm = SimpleNamespace(get_current_session=lambda: session)
    lifecycle = {"request_id": "one", "attempt": 1, "status": "disconnected"}
    client = SimpleNamespace(get_last_request_lifecycle=lambda: lifecycle)

    def record() -> None:
        Engine._persist_llm_request_lifecycle(core.engine, cm, client)

    async def turn(*_a: Any, **_kw: Any) -> dict[str, Any]:
        record()
        lifecycle.update(request_id="two", attempt=2, status="completed")
        record()
        record()
        return {"assistant_response": "done"}

    core.run_agent_prompt_in_session.side_effect = turn
    await AgentAdmissionService(core).spawn({"id": "worker", "initial_prompt": "task"})
    lifecycle.update(request_id="parent", attempt=3, status="disconnected")
    record()
    metrics = agent_tree_for(core).executor.get_stats()["metrics"]
    assert len(session.llm_request_lifecycles) == 3
    assert metrics["provider_attempts"] == 2
    assert metrics["provider_retries"] == 1
    assert metrics["provider_disconnects"] == 1
