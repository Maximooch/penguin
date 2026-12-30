"""Engine public imports, extension points and per-request lifetime."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from penguin.engine import (
    _CURRENT_ENGINE_RUN_STATE,
    Engine,
    EngineRunState,
    EngineSettings,
    LoopConfig,
    LoopState,
)


@pytest.mark.parametrize("first", ("penguin.engine", "penguin.llm.provider_turn"))
def test_cold_imports_share_the_engine_and_request_types(
    first: str, tmp_path: Path
) -> None:
    env = os.environ.copy()
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        env[key] = str(tmp_path)
    env["PENGUIN_WORKSPACE"] = str(tmp_path / "workspace")
    env["PENGUIN_PROVIDER_CREDENTIALS_STORE"] = str(tmp_path / "credentials.json")
    env["PENGUIN_PROVIDER_AUTH_STORE"] = str(tmp_path / "auth.json")
    env["PENGUIN_PROVIDER_CATALOG_BACKGROUND"] = "0"
    script = f"""
from importlib import import_module
import_module({first!r})
from penguin import engine
from penguin.engine_runtime import state
for name in state.__all__:
    assert getattr(engine, name) is getattr(state, name)
assert engine._CURRENT_ENGINE_RUN_STATE is state._CURRENT_ENGINE_RUN_STATE
assert engine.EngineSettings().token_budget_stop_enabled is False
assert all(hasattr(engine, key) for key in engine.__all__)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_task_and_response_share_loop_override_but_never_request_state() -> None:
    """An override should see the same scoped objects as tools and providers."""
    seen: dict[str, EngineRunState] = {}
    ready = asyncio.Event()
    clients = {"task": object(), "response": object()}

    class RecordingEngine(Engine):
        async def _iteration_loop(
            self, cm: Any, config: LoopConfig, max_iterations: int | None
        ) -> dict[str, Any]:
            state = _CURRENT_ENGINE_RUN_STATE.get()
            assert isinstance(state, EngineRunState)
            assert isinstance(state.loop_state, LoopState)
            assert state.loop_state is self._get_loop_state()
            assert self._get_runtime_api_client() is clients[config.mode]
            assert self._resolve_components(self.current_agent_id)[0] is cm
            seen[config.mode] = state
            if len(seen) == 2:
                ready.set()
            assert max_iterations is not None
            self.current_iteration = max_iterations
            self._record_provider_attempt_usage({"input_tokens": max_iterations})
            await asyncio.wait_for(ready.wait(), timeout=5)
            assert self.current_iteration == max_iterations
            usage = self._consume_provider_attempt_usage()
            assert usage["input_tokens"] == max_iterations
            return {
                "assistant_response": config.mode,
                "iterations": max_iterations,
                "status": "completed",
                "action_results": [],
            }

    manager = SimpleNamespace(conversation=SimpleNamespace(prepare_conversation=Mock()))
    engine = RecordingEngine(
        EngineSettings(), manager, object(), SimpleNamespace(), object()
    )
    initial_state = _CURRENT_ENGINE_RUN_STATE.get()
    task, response = await asyncio.gather(
        engine.run_task("one", max_iterations=2, api_client_override=clients["task"]),
        engine.run_response(
            "two", max_iterations=3, api_client_override=clients["response"]
        ),
    )
    assert task["assistant_response"] == "task"
    assert response["assistant_response"] == "response"
    assert seen["task"] is not seen["response"]
    assert seen["task"].provider_state is not seen["response"].provider_state
    assert _CURRENT_ENGINE_RUN_STATE.get() is initial_state
    assert engine.current_iteration == 0
