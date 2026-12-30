"""Exercise the optional demo against an isolated in-memory client."""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import yaml

from penguin.api_client import PenguinClient
from penguin.config import Config
from penguin.core_runtime.agent_lifecycle_facade import AgentLifecycleCoreFacade
from penguin.multi.admission import validate_spawn_request
from penguin.system.conversation_manager import ConversationManager
from penguin.system.state import Message, MessageCategory, Session
from scripts import phaseD_live_sub_agent_demo as demo
from scripts.recommended_models import load_catalog

if TYPE_CHECKING:
    from pathlib import Path


class _Core:
    def __init__(self, config: Config):
        self.config = config
        self.children: dict[str, dict[str, Any]] = {}
        self.conversation_manager = SimpleNamespace(
            get_agent_conversation=self._get,
            history_for_session=ConversationManager.history_for_session,
        )
        self.engine = SimpleNamespace(run_response=AsyncMock(side_effect=self._answer))

    def create_sub_agent(self, name: str, **options: Any) -> None:
        inspect.signature(AgentLifecycleCoreFacade.create_sub_agent).bind(
            self, name, **options
        )
        assert name not in self.children
        assert options["context_policy"] == "task"
        assert options["share_session"] is options["share_context_window"] is False
        assert options["parent_agent_id"] == "default"
        payload = {k: value for k, value in options.items() if value is not None}
        validate_spawn_request(
            {"id": name, "parent": payload.pop("parent_agent_id"), **payload}
        )
        self.children[name] = options

    async def _answer(
        self,
        prompt: str,
        *,
        agent_id: str,
        max_iterations: int,
        streaming: bool,
    ) -> dict[str, str]:
        assert agent_id in self.children
        assert max_iterations == 3 and not streaming and prompt
        return {"status": "completed", "assistant_response": "done"}

    def _get(self, agent_id: str, *, create_if_missing: bool) -> SimpleNamespace:
        assert not create_if_missing and agent_id in self.children
        return SimpleNamespace(
            session=Session(
                id=agent_id,
                messages=[
                    Message("system", "private instructions", MessageCategory.SYSTEM),
                    Message(
                        "tool", "private tool result", MessageCategory.SYSTEM_OUTPUT
                    ),
                    Message("assistant", "private state", MessageCategory.INTERNAL),
                    Message(
                        "assistant",
                        "done",
                        MessageCategory.DIALOG,
                        metadata={"private": True},
                    ),
                ],
            )
        )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Core:
    for name in (
        "PENGUIN_DEFAULT_MODEL",
        "PENGUIN_DEFAULT_PROVIDER",
        "PENGUIN_CLIENT_PREFERENCE",
        "PENGUIN_MODEL_ID",
        "PENGUIN_SHARED_CW_MAX",
        "PENGUIN_PHASED_DUMP",
    ):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.yml"
    path.write_text(
        yaml.safe_dump(load_catalog().configuration("router-team")), encoding="utf-8"
    )
    core = _Core(Config.load_config(path))

    async def initialize(client: PenguinClient) -> None:
        client._core = core
        client._initialized = True

    async def close(client: PenguinClient) -> None:
        client._core = None
        client._initialized = False

    monkeypatch.setattr(PenguinClient, "initialize", initialize)
    monkeypatch.setattr(PenguinClient, "close", close)
    return core


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [[], ["--li"]])
async def test_demo_requires_full_explicit_opt_in(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid() -> None:
        pytest.fail("CLI must reject this invocation before opening a client")

    monkeypatch.setattr("penguin.api_client.PenguinClient", forbid)
    with pytest.raises(SystemExit) as exc:
        await demo.main(argv)
    assert exc.value.code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["example", "legacy", "named", "override"])
async def test_only_the_configured_childs_visible_text_is_exported(
    client: _Core,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected_model = None
    expected_persona = "researcher"
    if mode == "legacy":
        expected_model = "moonshotai/kimi-k2-0905"
        client.config.model_configs[expected_model] = {"provider": "openrouter"}
        expected_persona = "research"
        client.config.agent_personas["research"] = SimpleNamespace(model=None)
    elif mode == "named":
        client.config.model_configs["moonshotai/kimi-k2-0905"] = {
            "provider": "openrouter"
        }
        expected_persona = "research"
        client.config.agent_personas["research"] = client.config.agent_personas.pop(
            "researcher"
        )
    elif mode == "override":
        expected_model = next(iter(client.config.model_configs))
        monkeypatch.setenv("PENGUIN_MODEL_ID", expected_model)
    output = tmp_path / "output.json"
    monkeypatch.setenv("PENGUIN_PHASED_DUMP", str(output))
    assert await demo.main(["--live"]) == 0
    assert len(client.children) == client.engine.run_response.await_count == 2
    for options in client.children.values():
        assert options["persona"] == expected_persona
        assert options.get("model_config_id") == expected_model
    content = output.read_text(encoding="utf-8")
    assert "private" not in content
    data = json.loads(content)
    assert {item["session_id"] for item in data} == set(client.children)
    for item in data:
        assert item["history"] == [{"role": "assistant", "content": "done"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["model", "persona", "unknown_id"])
async def test_missing_route_rejects_before_dispatch(
    client: _Core,
    invalid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if invalid == "model":
        client.config.agent_personas["researcher"].model = None
    elif invalid == "persona":
        client.config.agent_personas.clear()
    else:
        monkeypatch.setenv("PENGUIN_MODEL_ID", "unconfigured")
    with pytest.raises(ValueError):
        await demo.main(["--live"])
    assert not client.children
    client.engine.run_response.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["0", "-1", "invalid"])
async def test_invalid_context_limit_rejects_before_dispatch(
    client: _Core, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_SHARED_CW_MAX", value)
    with pytest.raises(SystemExit) as exc:
        await demo.main(["--live"])
    assert exc.value.code == 2
    client.engine.run_response.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"status": "error", "assistant_response": "private"},
        {"status": "max_iterations", "assistant_response": "private"},
        {"status": "completed", "error": {"message": "private"}},
        {"status": "completed", "assistant_response": "  "},
    ],
)
async def test_failed_scenario_stops_remaining_charges_and_export(
    client: _Core,
    response: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "private.json"
    monkeypatch.setenv("PENGUIN_PHASED_DUMP", str(target))
    client.engine.run_response.side_effect = [response]
    with pytest.raises(RuntimeError, match="Research scenario") as exc:
        await demo.main(["--live"])
    client.engine.run_response.assert_awaited_once()
    assert len(client.children) == 1
    assert not target.exists()
    captured = capsys.readouterr()
    assert "private" not in captured.out + captured.err + str(exc.value)
