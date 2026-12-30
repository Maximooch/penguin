"""Restart native tasks through real Engine, APIClient, sessions and tool receipts."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.engine import Engine, EngineSettings
from penguin.llm.api_client import APIClient
from penguin.llm.background_checkpoint import BackgroundRecoveryError, claim_checkpoint
from penguin.llm.model_config import ModelConfig
from penguin.system.conversation import ConversationSystem
from penguin.system.session_manager import SessionManager

if TYPE_CHECKING:
    from pathlib import Path


class PowerLoss(BaseException):
    """Escape ordinary retry and exception handling, then discard every live object."""


def _answer(text: str = "complete") -> list[dict[str, Any]]:
    return [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }
    ]


def _effect(call_id: str = "call_write") -> list[dict[str, Any]]:
    return [
        {
            "type": "function_call",
            "id": f"item_{call_id}",
            "call_id": call_id,
            "name": "write_file",
            "arguments": '{"path":"a.txt","content":"ok"}',
        }
    ]


class Provider:
    """Model server that outlives the client and records every submission."""

    def __init__(self, *outputs: list[dict[str, Any]]) -> None:
        self.outputs = list(outputs)
        self.created: list[dict[str, Any]] = []
        self.retrieved: list[str] = []
        self.accepted: dict[str, dict[str, Any]] = {}
        self.executed: list[str] = []
        self.lose_acceptance = False
        self.interrupt_poll = 0
        self.interrupt_tool = False

    async def create(self, **payload: Any) -> dict[str, Any]:
        self.created.append(payload)
        number = len(self.created)
        response_id = f"resp_{number}"
        response = {
            "id": response_id,
            "model": payload["model"],
            "status": "completed",
            "metadata": payload.get("metadata", {}),
            "output": self.outputs.pop(0),
            "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
        }
        self.accepted[response_id] = response
        if self.lose_acceptance:
            self.lose_acceptance = False
            raise PowerLoss
        if self.interrupt_poll == number:
            return {**response, "status": "queued", "output": []}
        return response

    async def retrieve(self, response_id: str) -> dict[str, Any]:
        self.retrieved.append(response_id)
        if self.interrupt_poll:
            self.interrupt_poll = 0
            raise PowerLoss
        return self.accepted[response_id]

    async def execute(self, name: str, arguments: dict[str, Any]) -> str:
        self.executed.append(name)
        if self.interrupt_tool:
            self.interrupt_tool = False
            raise PowerLoss
        return "wrote exactly once"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "background")
    monkeypatch.setenv("OPENAI_API_KEY", "test-api-key")
    monkeypatch.setenv("PENGUIN_PARALLEL_TOOLS", "0")
    for key in (
        "OPENAI_OAUTH_ACCESS_TOKEN",
        "PENGUIN_OPENAI_TASK_LIMIT_USD",
        "OPENAI_ACCOUNT_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        "penguin.llm.adapters.openai.get_provider_credential", lambda _: None
    )
    monkeypatch.setattr("penguin.llm.openai_background._POLL_INTERVAL_SECONDS", 0)


def _engine(
    directory: Path, provider: Provider, session_id: str | None = None
) -> Engine:
    store = SessionManager(base_path=str(directory), auto_save_interval=0)
    if session_id:
        assert store.load_session(session_id, require_existing_session=True)
    conversation = ConversationSystem(session_manager=store)
    manager = SimpleNamespace(
        conversation=conversation,
        get_current_session=lambda: conversation.session,
        add_action_result=conversation.add_action_result,
        save=conversation.save,
        core=None,
    )
    tools = SimpleNamespace(
        execute_tool=provider.execute,
        get_responses_tools=lambda: [
            {
                "type": "function",
                "name": "write_file",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                },
            }
        ],
    )
    client = APIClient(
        ModelConfig(
            model="gpt-5.2",
            provider="openai",
            client_preference="native",
            api_key="test-api-key",
            native_tools=True,
            streaming_enabled=False,
        )
    )
    client.client_handler._client = SimpleNamespace(
        api_key="test-api-key",
        base_url="https://api.openai.com/v1",
        responses=provider,
    )
    return Engine(
        EngineSettings(retry_attempts=0), manager, client, tools, SimpleNamespace()
    )


def _session(engine: Engine) -> Any:
    return engine.conversation_manager.conversation.session


async def _run(engine: Engine, **options: Any) -> dict[str, Any]:
    return await engine.run_task(
        "Perform one update",
        task_id="task-local",
        task_name="Update",
        enable_events=False,
        max_iterations=3,
        **options,
    )


async def _resume(engine: Engine, **options: Any) -> dict[str, Any]:
    return await engine.resume_background_task(
        "task-local",
        session_id=_session(engine).id,
        **options,
    )


def _crash_during_poll(directory: Path) -> None:
    """Exit the disposable worker without context manager or lock cleanup."""
    provider = Provider(_answer())
    provider.interrupt_poll = 1
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "penguin.llm.adapters.openai.get_provider_credential", lambda _: None
        )
        patch.setattr("penguin.llm.openai_background._POLL_INTERVAL_SECONDS", 0)
        engine = _engine(directory, provider)

        async def exit_worker(response_id: str) -> None:
            (directory / "fake-provider").write_text(
                json.dumps(
                    {
                        "id": _session(engine).id,
                        "response": provider.accepted[response_id],
                    }
                ),
                encoding="utf-8",
            )
            os._exit(37)

        patch.setattr(provider, "retrieve", exit_worker)
        asyncio.run(_run(engine))


@pytest.mark.asyncio
async def test_unclean_worker_exit_releases_claim_and_recovers_from_disk(
    tmp_path: Path,
) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    env = {
        **os.environ,
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "APPDATA": str(profile / "AppData"),
        "XDG_CONFIG_HOME": str(profile / ".config"),
        "PENGUIN_WORKSPACE": str(profile / "workspace"),
        "PENGUIN_PROVIDER_CREDENTIALS_STORE": str(profile / "credentials.json"),
        "PENGUIN_PROVIDER_AUTH_STORE": str(profile / "auth.json"),
    }
    worker = await asyncio.to_thread(
        subprocess.run,
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            "-c",
            "from tests.llm.test_background_task import _crash_during_poll; "
            "from pathlib import Path; import sys; "
            "_crash_during_poll(Path(sys.argv[1]))",
            str(tmp_path),
        ],
        capture_output=True,
        env=env,
        timeout=45,
        check=False,
    )
    assert worker.returncode == 37, worker.stderr.decode(errors="replace")
    saved = json.loads((tmp_path / "fake-provider").read_text(encoding="utf-8"))
    provider = Provider()
    provider.accepted["resp_1"] = saved["response"]
    restarted = _engine(tmp_path, provider, saved["id"])
    result = await _resume(restarted)
    assert result["assistant_response"] == "complete"
    assert not provider.created
    assert provider.retrieved == ["resp_1"]


@pytest.mark.asyncio
async def test_restart_retrieves_only_the_accepted_response(tmp_path: Path) -> None:
    provider = Provider(_answer())
    provider.interrupt_poll = 1
    first = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(first)
    sid = _session(first).id
    restarted = _engine(tmp_path, provider, sid)
    result = await _resume(restarted)
    assert result["assistant_response"] == "complete"
    assert result["iterations"] == 1
    assert result["task"]["id"] == "task-local"
    assert result["task"]["prompt"] == "Perform one update"
    assert len(provider.created) == 1
    assert provider.retrieved == ["resp_1", "resp_1"]
    assert [m.role for m in _session(restarted).messages] == ["user", "assistant"]
    with pytest.raises(BackgroundRecoveryError):
        await _resume(restarted)


@pytest.mark.asyncio
async def test_unknown_acceptance_requires_a_matching_provider_marker(
    tmp_path: Path,
) -> None:
    provider = Provider(_answer())
    provider.lose_acceptance = True
    first = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(first)
    restarted = _engine(tmp_path, provider, _session(first).id)
    diagnostic = await _resume(restarted)
    assert diagnostic["reason"] == "unknown_provider_acceptance"
    with pytest.raises(BackgroundRecoveryError, match="response ID"):
        await _resume(restarted, response_id="../another-response")
    assert not provider.retrieved
    provider.accepted["resp_unrelated"] = {
        **provider.accepted["resp_1"],
        "id": "resp_unrelated",
        "metadata": {},
    }
    wrong = await _resume(restarted, response_id="resp_unrelated")
    assert wrong["status"] in {"provider_error", "provider_recoverable_error", "error"}
    assert len(provider.created) == 1
    result = await _resume(restarted, response_id="resp_1")
    assert result["assistant_response"] == "complete"
    assert len(provider.created) == 1


@pytest.mark.asyncio
async def test_restart_requires_external_reconciliation_after_admission(
    tmp_path: Path,
) -> None:
    provider = Provider(_effect(), _answer())
    provider.interrupt_tool = True
    first = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(first)
    restarted = _engine(tmp_path, provider, _session(first).id)
    diagnostic = await _resume(restarted)
    assert diagnostic["reason"] == "unknown_tool_outcome"
    assert provider.executed == ["write_file"]
    assert not provider.retrieved
    identity = diagnostic["pending_tools"]["call_write"]
    verified = {
        **identity,
        "status": "completed",
        "output": "verified by reading a.txt",
    }
    with pytest.raises(BackgroundRecoveryError):
        await _resume(
            restarted,
            resolutions={"call_write": {**verified, "arguments_hash": "wrong"}},
        )
    result = await _resume(restarted, resolutions={"call_write": verified})
    assert result["assistant_response"] == "complete"
    assert result["iterations"] == 2
    assert result["action_results"][0]["result"] == verified["output"]
    assert provider.executed == ["write_file"]
    assert len(provider.created) == 2
    assert provider.retrieved == ["resp_1"]
    assert [m.role for m in _session(restarted).messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


@pytest.mark.asyncio
async def test_partial_batch_resolutions_survive_another_restart(
    tmp_path: Path,
) -> None:
    provider = Provider([*_effect("one"), *_effect("two")], _answer())
    provider.interrupt_tool = True
    engine = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(engine)
    sid = _session(engine).id
    current = _engine(tmp_path, provider, sid)
    pending = (await _resume(current))["pending_tools"]
    assert set(pending) == {"one", "two"}
    remaining = await _resume(
        current,
        resolutions={
            "two": {**pending["two"], "status": "cancelled", "output": "not executed"}
        },
    )
    assert list(remaining["pending_tools"]) == ["one"]
    assert provider.retrieved == []
    restarted = _engine(tmp_path, provider, sid)
    assert (await _resume(restarted))["pending_tools"] == remaining["pending_tools"]
    settled = await _resume(
        restarted,
        resolutions={
            "one": {**pending["one"], "status": "completed", "output": "verified"}
        },
    )
    assert [result["tool_call_id"] for result in settled["action_results"]] == [
        "one",
        "two",
    ]
    assert provider.executed == ["write_file"]
    assert provider.retrieved == ["resp_1"]
    assert len(provider.created) == 2


@pytest.mark.asyncio
async def test_mid_request_route_change_never_falls_back_to_a_new_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = Provider(_answer())
    provider.interrupt_poll = 1
    first = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(first)
    current = _engine(tmp_path, provider, _session(first).id)

    async def switch_route() -> None:
        monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "http")
        return None

    monkeypatch.setattr(
        current.api_client.client_handler,
        "_resolve_oauth_record_for_request",
        switch_route,
    )
    result = await _resume(current)
    assert result["status"] in {"provider_error", "provider_recoverable_error", "error"}
    assert provider.retrieved == ["resp_1"]
    assert len(provider.created) == 1


@pytest.mark.asyncio
async def test_reconcile_settled_result_missing_from_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = Provider([*_answer("checking"), *_effect()], _answer())
    first = _engine(tmp_path, provider)

    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(ConversationSystem, "add_action_result", interrupted)
        with pytest.raises(PowerLoss):
            await _run(first)
    restarted = _engine(tmp_path, provider, _session(first).id)
    assert [m.role for m in _session(restarted).messages] == ["user", "assistant"]
    result = await _resume(restarted)
    assert result["assistant_response"] == "complete"
    assert result["action_results"][0]["result"] == "wrote exactly once"
    assert provider.executed == ["write_file"]
    assert provider.retrieved == ["resp_1"]
    assert [m.content for m in _session(restarted).messages] == [
        "Perform one update",
        "checking",
        "wrote exactly once",
        "complete",
    ]


@pytest.mark.asyncio
async def test_restore_second_iteration_and_prior_budget_without_resubmission(
    tmp_path: Path,
) -> None:
    provider = Provider(_effect(), _effect("second"), _answer("must not run"))
    provider.interrupt_poll = 2
    first = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(first, token_budget=50, task_context={"private": "task-value"})
    restarted = _engine(tmp_path, provider, _session(first).id)
    with pytest.raises(BackgroundRecoveryError, match="context"):
        await _resume(restarted)
    result = await _resume(restarted, task_context={"private": "task-value"})
    assert result["status"] == "budget_limited"
    assert result["iterations"] == 2
    assert result["usage"]["total_tokens"] == 50
    assert [item["tool_call_id"] for item in result["action_results"]] == [
        "call_write",
        "second",
    ]
    assert len(provider.created) == 2
    assert provider.retrieved == ["resp_2", "resp_2"]
    assert provider.executed == ["write_file", "write_file"]


@pytest.mark.asyncio
async def test_crash_before_call_record_still_reads_delivery_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = Provider(_effect(), _answer())
    first = _engine(tmp_path, provider)

    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(first, "_persist_tool_call_record", interrupted)
        with pytest.raises(PowerLoss):
            await _run(first)
    restarted = _engine(tmp_path, provider, _session(first).id)
    assert not _session(restarted).tool_call_records
    diagnostic = await _resume(restarted)
    assert diagnostic["reason"] == "unknown_tool_outcome"
    assert not provider.executed
    assert not provider.retrieved
    identity = diagnostic["pending_tools"]["call_write"]
    result = await _resume(
        restarted,
        resolutions={
            "call_write": {
                **identity,
                "status": "cancelled",
                "output": "verified that no write occurred",
            },
        },
    )
    assert result["assistant_response"] == "complete"
    assert not provider.executed
    assert result["action_results"][0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_ordinary_route_does_not_create_any_recovery_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "http")
    provider = Provider(_answer())
    engine = _engine(tmp_path, provider)
    result = await _run(engine)
    assert result["assistant_response"] == "complete"
    assert not (tmp_path / ".background-tasks").exists()
    assert not provider.created[0].get("metadata")


@pytest.mark.asyncio
async def test_wrong_session_credentials_history_and_lock_cannot_resume(
    tmp_path: Path,
) -> None:
    provider = Provider(_answer())
    provider.interrupt_poll = 1
    first = _engine(tmp_path, provider)
    with pytest.raises(PowerLoss):
        await _run(first)
    restarted = _engine(tmp_path, provider, _session(first).id)
    with pytest.raises(BackgroundRecoveryError):
        await restarted.resume_background_task("task-local", session_id="other")
    with pytest.raises(BackgroundRecoveryError):
        await restarted.resume_background_task("wrong", session_id=_session(first).id)
    sdk = restarted.api_client.client_handler.client
    sdk.api_key = "changed-key"
    with pytest.raises(BackgroundRecoveryError):
        await _resume(restarted)
    sdk.api_key = "test-api-key"
    conversation = restarted.conversation_manager.conversation
    with claim_checkpoint(conversation.session_manager, conversation.session) as store:
        assert "test-api-key" not in store.path.read_text(encoding="utf-8")
        with pytest.raises(BackgroundRecoveryError, match="active"):
            await _resume(restarted)
    conversation.add_message("user", "different task")
    with pytest.raises(BackgroundRecoveryError, match="unrelated"):
        await _resume(restarted)
    assert len(provider.created) == 1
    assert provider.retrieved == ["resp_1"]
