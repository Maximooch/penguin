"""Exercise worker I/O, isolation and shutdown without a Docker daemon."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from penguin.agent import container_runner
from penguin.agent.container_executor import ContainerExecutor
from penguin.agent.container_runner import MAX_FRAME
from penguin.llm.contracts import LLMCallResult
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.utils.errors import PenguinError


class _Client:
    def __init__(self) -> None:
        self.system_prompt = "private parent prompt"
        self.get_response_result = AsyncMock(return_value=LLMCallResult(text="hello"))

    def set_system_prompt(self, prompt: str) -> None:
        self.system_prompt = prompt


@pytest.mark.asyncio
async def test_real_worker_pipe_with_text_only_host_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the worker program in a real subprocess with a fake host provider."""
    client = _Client()
    spawn = asyncio.create_subprocess_exec
    args_seen = []

    async def launch(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        args_seen.extend(args)
        assert "GITHUB_TOKEN" not in kwargs["env"]
        assert "DOCKER_HOST" not in kwargs["env"]
        # Run only the installed module locally. The trusted test environment
        # already has a disposable profile and the checkout's uv environment.
        kwargs["env"].update(
            {
                key: os.environ[key]
                for key in (
                    "UV_PROJECT_ENVIRONMENT",
                    "UV_CACHE_DIR",
                    "PENGUIN_WORKSPACE",
                )
                if key in os.environ
            }
        )
        return await spawn("uv", "run", "--no-sync", "python", "-c", args[-1], **kwargs)

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    result = await ContainerExecutor(api_client=client).execute_agent(
        {"name": "worker", "limits": {"max_tokens": 125}}, "Hi", {"private": "secret"}
    )
    assert result == {
        "status": "completed",
        "assistant_response": "hello",
        "action_results": [],
    }
    client.get_response_result.assert_awaited_once_with(
        messages=[{"role": "user", "content": "Hi"}],
        stream=False,
        tools=[],
        max_output_tokens=125,
    )
    assert client.system_prompt == "private parent prompt"
    assert args_seen[:3] == ["docker", "run", "--rm"]
    assert "--network=none" in args_seen and "--read-only" in args_seen
    assert "--mount" not in args_seen and "--pull=never" in args_seen
    assert not any("synthetic" in a or "secret" in a or "Hi" == a for a in args_seen)


@pytest.mark.parametrize("writable", [False, True])
def test_mount_requires_explicit_execution_checkout(
    tmp_path: Path, writable: bool
) -> None:
    executor = ContainerExecutor(
        workspace_mount=str(tmp_path), writable=writable, worker="offline"
    )
    with pytest.raises(PenguinError):
        executor._mount()
    with execution_context_scope(
        ExecutionContext(project_root=str(tmp_path), allowed_roots=())
    ):
        with pytest.raises(PenguinError):
            executor._mount()
    with execution_context_scope(
        ExecutionContext(
            project_root=str(tmp_path),
            allowed_roots=(str(tmp_path),),
            session_id="session",
            request_id="run",
            agent_id="worker",
        )
    ):
        if writable:
            with pytest.raises(PenguinError, match="agent scope"):
                executor._command({"name": "other"}, tmp_path / "fixture")
        args = executor._command({"name": "worker"}, tmp_path / "fixture")
    spec = args[args.index("--mount") + 1]
    assert "dst=/workspace" in spec and "bind-recursive=disabled" in spec
    assert ("readonly" not in spec) is writable
    assert "-v" not in args and "/tmp:/tmp:rw" not in args
    assert "--cap-drop=ALL" in args and "--security-opt=no-new-privileges" in args


@pytest.mark.parametrize(
    "config",
    [
        {"mounts": [{"host_path": "/tmp"}]},
        {"env": {"API_KEY": "bad"}},
        {"tools": ["shell"]},
        {"limits": {"max_memory_mb": -1}},
        {"security": {"sandbox_type": "firecracker"}},
        {"security": {"allowed_outbound_domains": ["example.org"]}},
        {"type": "untrusted.agent.Class"},
        {"limits": {"max_wall_clock_sec": float("inf")}},
    ],
)
@pytest.mark.asyncio
async def test_untrusted_sandbox_overrides_never_launch(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    result = await ContainerExecutor(api_client=_Client()).execute_agent(
        config, "prompt"
    )
    assert result["status"] == "error" and not result["fallback_used"]
    spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_docker_cannot_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client()
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError)
    )
    result = await ContainerExecutor(api_client=client).execute_agent({}, "test")
    assert result["status"] == "error" and not result["fallback_used"]
    assert not client.get_response_result.called


class _Process:
    def __init__(self) -> None:
        self.stdin = self
        self.stdout = asyncio.StreamReader(limit=MAX_FRAME)
        self.sent: list[bytes] = []
        self.returncode: int | None = None
        self.started = asyncio.Event()

    def write(self, data: bytes) -> None:
        self.sent.append(data)
        self.started.set()

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    def kill(self) -> None:
        self.returncode = -1
        self.stdout.feed_eof()

    async def wait(self) -> int | None:
        return self.returncode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["invalid", "oversize", "unexpected", "timeout", "cancel"]
)
async def test_cleanup_always_targets_only_owned_container(
    monkeypatch: pytest.MonkeyPatch, fault: str, tmp_path: Path
) -> None:
    worker = _Process()
    client = _Client()
    if fault == "invalid":
        worker.stdout.feed_data(b"not json\n")
    if fault == "unexpected":
        worker.stdout.feed_data(b'{"op":"infer","prompt":"different"}\n')
    if fault == "oversize":
        worker.stdout.feed_data(b"x" * (MAX_FRAME + 2) + b"\n")
    commands = []
    identifier = "e" * 64

    async def launch(*args: str, **kwargs: Any) -> Any:
        commands.append(args)
        if args[:2] == ("docker", "run"):
            path = Path(args[args.index("--cidfile") + 1])
            path.write_text(identifier, encoding="ascii")
            return worker
        assert args == ("docker", "rm", "--force", identifier)
        assert "DOCKER_HOST" not in kwargs["env"]
        return SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setenv("DOCKER_HOST", "tcp://unrelated.invalid")
    task = asyncio.create_task(
        ContainerExecutor(api_client=client).execute_agent(
            {"limits": {"max_wall_clock_sec": 0.5 if fault == "timeout" else 10}},
            "prompt",
            {"project_id": "p", "token": "private-value"},
        )
    )
    await asyncio.wait_for(worker.started.wait(), 3)
    if fault == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task)["status"] == "error"
    assert json.loads(worker.sent[0])["context"] == {"project_id": "p"}
    assert len(commands) == 2 and worker.returncode == -1
    assert not client.get_response_result.called
    assert not Path(commands[0][commands[0].index("--cidfile") + 1]).exists()


@pytest.mark.asyncio
async def test_trusted_image_handler_can_process_an_explicit_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def handler(
        prompt: str, context: dict[str, str], workspace: Path
    ) -> dict[str, str]:
        assert workspace.as_posix() == "/workspace"
        assert context == {"project_id": "test"}
        (tmp_path / "result.txt").write_text(prompt)
        return {"status": "completed"}

    def installed(**kwargs: str) -> list[Any]:
        assert kwargs == {"group": "penguin.container_agents", "name": "fixture"}
        return [SimpleNamespace(load=lambda: handler)]

    monkeypatch.setattr(container_runner, "entry_points", installed)
    request = {
        "version": 1,
        "worker": "fixture",
        "prompt": "hello",
        "context": {"project_id": "test"},
    }
    with open(os.devnull, "r+b") as pipe:
        assert (await container_runner._run(request, pipe, pipe))[
            "status"
        ] == "completed"
    assert (tmp_path / "result.txt").read_text() == "hello"
