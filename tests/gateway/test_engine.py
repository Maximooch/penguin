"""Exercise the real Core, Engine, MessageBus, repositories and provider boundary."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.config import TASK_COMPLETION_PHRASE, Config
from penguin.core import PenguinCore
from penguin.core_runtime.isolation import RuntimeServices
from penguin.core_runtime.session_lookup import iter_session_managers
from penguin.gateway.channels import DeliveryConfig, InboundContext, MCPAdapter
from penguin.gateway.dispatch import Dispatcher
from penguin.gateway.jobs import JobStore, ScheduledJob
from penguin.gateway.scheduler import SchedulerService
from penguin.llm.model_config import ModelConfig
from penguin.system.execution_context import get_current_execution_context
from penguin.system.message_bus import MessageBus
from penguin.tools.tool_manager import ToolManager
from penguin.web.services.gateway_activity import transcript

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class RecordingClient:
    """No network client. Capture exactly what the Engine passes to a provider."""

    def __init__(self) -> None:
        self.model_config = ModelConfig(model="test-model", provider="openai")
        self.system_prompt = ""
        self.client_handler = None
        self.requests: list[tuple[str, str]] = []

    def set_system_prompt(self, prompt: str) -> None:
        self.system_prompt = prompt

    async def get_response(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        scope = get_current_execution_context()
        assert scope and scope.session_id
        self.requests.append((scope.session_id, json.dumps(messages)))
        await asyncio.sleep(0)
        if scope.session_id.startswith("gw_job_"):
            return "scheduled-answer " + TASK_COMPLETION_PHRASE
        return "fake-answer"


@pytest.fixture
def runtime(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Dispatcher]:
    monkeypatch.chdir(project)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    client = RecordingClient()
    with RuntimeServices().activate():
        config = Config(workspace_path=workspace, model_config=client.model_config)
        manager = ToolManager(
            {"workspace_path": str(workspace)}, Mock(), fast_startup=True
        )
        core = PenguinCore(
            config=config,
            model_config=client.model_config,
            api_client=client,
            tool_manager=manager,
        )
        try:
            dispatcher = Dispatcher(core, project, MessageBus.get_instance())
            dispatcher.register("mcp", MCPAdapter())
            yield dispatcher
        finally:
            for store in iter_session_managers(core.conversation_manager):
                if hasattr(store, "_stop_auto_save"):
                    store._stop_auto_save.set()


async def test_direct_cli_binds_memory_to_the_engine_session(
    runtime: Dispatcher, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.cli import cli
    from penguin.cli.interface import PenguinInterface

    core = runtime.core
    monkeypatch.setattr(cli, "_core", core)
    (project / ".penguin" / "workspace" / "MEMORY.md").write_text("private-cli-notes")
    session_id = core.conversation_manager.get_conversation_id()
    await cli._run_penguin_direct_prompt("direct-turn", "json")
    session, prompt = core.api_client.requests[-1]
    assert session == session_id
    assert "private-cli-notes" in prompt and "direct-turn" in prompt
    interactive = PenguinInterface(core)
    await interactive.process_input({"text": "interactive-turn"})
    _, prompt = core.api_client.requests[-1]
    assert "private-cli-notes" in prompt and "interactive-turn" in prompt
    await core.process({"text": "ordinary-request"}, streaming=False)
    _, prompt = core.api_client.requests[-1]
    assert "ordinary-request" in prompt and "private-cli-notes" not in prompt


async def test_concurrent_sessions_resume_and_bootstrap(
    runtime: Dispatcher, project: Path
) -> None:
    files = project / ".penguin" / "workspace"
    (files / "SYSTEM.md").write_text("initial-public-rule")
    (files / "MEMORY.md").write_text("private-operator-memory")
    core = runtime.core
    store = core.conversation_manager.session_manager
    before = store.current_session
    requests = core.api_client.requests
    cli, hook, mcp = await asyncio.gather(
        *[
            runtime.request(
                name, InboundContext(text=f"only-{name}", session_id="thread")
            )
            for name in ("cli", "webhook", "mcp")
        ]
    )
    assert {result.text for result in (cli, hook, mcp)} == {"fake-answer"}
    assert len(requests) == 3
    prompts = dict(requests)
    for name, result in (("cli", cli), ("webhook", hook), ("mcp", mcp)):
        prompt = prompts[result.session_id]
        assert f"only-{name}" in prompt and "initial-public-rule" in prompt
        assert ("private-operator-memory" in prompt) == (name == "cli")
        assert not any(
            f"only-{other}" in prompt for other in {"cli", "webhook", "mcp"} - {name}
        )
        assert (store.base_path / f"{result.session_id}.json").exists()
    assert store.current_session is before
    (files / "SYSTEM.md").write_text("updated-public-rule")
    # Force the same durable lookup used after a worker restart.
    store.sessions.pop(cli.session_id, None)
    again = await runtime.request(
        "cli", InboundContext(text="follow-up", session_id=cli.session_id)
    )
    assert again.session_id == cli.session_id
    prompt = requests[-1][1]
    assert "updated-public-rule" in prompt and "initial-public-rule" not in prompt
    assert "only-cli" in prompt and "follow-up" in prompt
    assert store.current_session is before
    raw = (store.base_path / f"{cli.session_id}.json").read_text(encoding="utf-8")
    assert "operator-memory" not in raw and "public-rule" not in raw
    assert [row["text"] for row in transcript(core, cli.session_id)] == [
        "only-cli",
        "fake-answer",
        "follow-up",
        "fake-answer",
    ]


async def test_scheduled_task_delivers_to_chat_without_turn_replay(
    runtime: Dispatcher, project: Path
) -> None:
    files = project / ".penguin" / "workspace"
    (files / "MEMORY.md").write_text("private-operator-memory")
    core = runtime.core
    job_store = JobStore(core.project_manager.storage.db_path, project)
    scheduler = SchedulerService(job_store, runtime, clock=lambda: 60)
    target = await runtime.request("cli", InboundContext(text="chat-only"))
    job = ScheduledJob(
        id="daily",
        interval_seconds=60,
        prompt="scheduled-only",
        delivery=DeliveryConfig(channel="session", target=target.session_id),
    )
    job_store.add(job, 0)
    await asyncio.wait_for(asyncio.gather(*await scheduler.tick()), timeout=10)
    (run,) = job_store.history("daily")
    assert run["status"] == "succeeded", run
    assert run["delivery_status"] == "delivered"
    requests = core.api_client.requests
    assert len(requests) == 2
    session, prompt = requests[-1]
    assert session == run["session_id"] and session != target.session_id
    assert "scheduled-only" in prompt and "chat-only" not in prompt
    assert "private-operator-memory" not in prompt
    assert "scheduled-answer" in transcript(core, target.session_id)[-1]["text"]
    assert "scheduled-answer" in transcript(core, session)[-1]["text"]


@pytest.mark.parametrize(
    ("finish", "expected_error"),
    [("done", None), ("blocked", "TASK_BLOCKED"), ("partial", "TASK_PARTIAL")],
)
async def test_heartbeat_with_explicit_task_completion(
    runtime: Dispatcher,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    finish: str,
    expected_error: str | None,
) -> None:
    """The Engine can end a task with a finish_task call and no assistant text."""
    core = runtime.core
    outcome = {"status": finish, "summary": "Reviewed the garden"}
    step = AsyncMock(
        return_value={
            "assistant_response": "",
            "action_results": [
                {
                    "action": "finish_task",
                    "status": "completed",
                    "result": "Task marked for review.",
                    "tool_arguments": json.dumps(outcome),
                }
            ],
        }
    )
    monkeypatch.setattr(core.engine, "_llm_step", step)
    store = JobStore(core.project_manager.storage.db_path, project)
    scheduler = SchedulerService(store, runtime, clock=lambda: 30)
    job = ScheduledJob(
        id="review",
        interval_seconds=30,
        prompt="Check garden",
        delivery=DeliveryConfig(channel="channel", target="cli"),
    )
    store.add(job, 0)
    with runtime.cli.subscribe() as results:
        await asyncio.wait_for(asyncio.gather(*await scheduler.tick()), timeout=10)
        step.assert_awaited_once()
        (run,) = store.history(job.id)
        assert run["error"] == expected_error
        if expected_error:
            assert run["status"] == "failed"
            assert run["delivery_status"] == "not_attempted"
        else:
            assert run["status"] == "pending_review"
            assert run["delivery_status"] == "delivered"
            delivery = results.get_nowait()
            assert delivery["text"] == outcome["summary"]
            assert delivery["run_id"] == run["run_id"]
            assert "review_required" not in delivery
        assert results.empty()
        assert not await scheduler.tick()
    assert transcript(core, run["session_id"])[-1]["text"] == outcome["summary"]
    assert outcome["summary"] not in json.dumps(run)
