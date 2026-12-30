"""The async compatibility surface uses supervised, owner-scoped processes."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.utils import ProcessManager
from penguin.utils.notebook import NotebookExecutor

if TYPE_CHECKING:
    from pathlib import Path


def _command(code: str) -> str:
    args = [sys.executable, "-u", "-c", code]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


def _shell() -> str:
    return _command(
        "import sys, os; "
        "[print('reply:' + line.strip(), flush=True) for line in sys.stdin]"
    )


@pytest.mark.asyncio
async def test_silent_attach_reentry_reuse_and_shutdown(tmp_path: Path) -> None:
    manager = ProcessManager(log_dir=tmp_path / "logs")
    try:
        assert "started" in await manager.start_process("worker", _shell())
        assert "already running" in await manager.start_process("worker", _shell())
        reader = await asyncio.wait_for(manager.enter_process("worker"), timeout=2)
        assert reader is not None
        assert await manager.list_processes() == {"worker": "Running"}
        assert "running" in await manager.get_process_status("worker")
        assert "reply:first" in await manager.send_command("worker", "first")
        assert "Exited" in await manager.exit_process("worker")
        assert "Not connected" in await manager.send_command("worker", "ignored")
        assert await reader.read(128) == b""
        assert await manager.enter_process("worker") is not None
        assert "reply:second" in await manager.send_command("worker", "second")
        assert "stopped" in await manager.stop_process("worker")
        assert "not found" in await manager.stop_process("worker")
        assert "started" in await manager.start_process("worker", _shell())
        assert await manager.enter_process("worker") is not None
        assert "reply:new" in await manager.send_command("worker", "new")
        assert await reader.read(128) == b""
    finally:
        await manager.close()
    assert not manager._runtime.list_processes()
    await manager.close()
    with pytest.raises(RuntimeError, match="closed"):
        await manager.start_process("after", _shell())


@pytest.mark.asyncio
async def test_names_and_existing_attachments_never_cross_owners(
    tmp_path: Path,
) -> None:
    manager = ProcessManager(log_dir=tmp_path / "logs")
    first = ExecutionContext(session_id="s", agent_id="first", directory=str(tmp_path))
    try:
        with execution_context_scope(first):
            await manager.start_process("same", _shell())
            reader = await manager.enter_process("same")
            assert reader is not None
        for other in (
            ExecutionContext(session_id="s", agent_id="second"),
            ExecutionContext(session_id="t", agent_id="first"),
        ):
            with execution_context_scope(other):
                assert await manager.list_processes() == {}
                assert await manager.enter_process("same") is None
                assert "not found" in await manager.get_process_status("same")
                assert "not found" in await manager.stop_process("same")
                assert "Not connected" in await manager.send_command("same", "hidden")
                with pytest.raises(PermissionError):
                    await reader.read()
                assert "started" in await manager.start_process("same", _shell())
                assert await manager.enter_process("same") is not None
                assert "reply:local" in await manager.send_command("same", "local")
        with execution_context_scope(first):
            assert "reply:owner" in await manager.send_command("same", "owner")
    finally:
        await manager.close()


def test_notebook_attachment_survives_a_new_event_loop(tmp_path: Path) -> None:
    notebook = object.__new__(NotebookExecutor)
    notebook.process_manager = ProcessManager(log_dir=tmp_path / "logs")
    notebook.current_process = None
    try:
        asyncio.run(notebook.process_manager.start_process("shell", _shell()))
        assert "Entered" in asyncio.run(notebook.enter_process("shell"))
        assert "reply:ok" in asyncio.run(notebook.send_command("ok"))
        assert "Exited" in asyncio.run(notebook.exit_process())
        assert "Not currently" in asyncio.run(notebook.send_command("no"))
    finally:
        asyncio.run(notebook.process_manager.close())


@pytest.mark.asyncio
async def test_interactive_child_receives_scoped_environment_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_TOOL_ENVIRONMENT", "hosted")
    monkeypatch.setenv("LINK_INFERENCE_SERVICE_TOKEN", "synthetic-service-key")
    manager = ProcessManager(log_dir=tmp_path / "logs")
    scope = ExecutionContext(directory=str(tmp_path))
    command = _command(
        "import sys, os; "
        "sys.stdin.readline(); "
        "print(os.getcwd(), os.getenv('LINK_INFERENCE_SERVICE_TOKEN', 'filtered')); "
        "sys.stdin.readline()"
    )
    try:
        with execution_context_scope(scope):
            await manager.start_process("env", command)
            assert await manager.enter_process("env") is not None
            output = await manager.send_command("env", "get")
            assert "filtered" in output
            assert "synthetic-service-key" not in output
            assert os.path.normcase(str(tmp_path)) in os.path.normcase(output)
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_slow_stop_never_blocks_async_registry_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProcessManager(log_dir=tmp_path / "logs")
    entered, finish = threading.Event(), threading.Event()
    stop = manager._runtime.stop

    def slow_stop(handle: str) -> dict:
        entered.set()
        assert finish.wait(5)
        return stop(handle)

    try:
        await manager.start_process("worker", _shell())
        with monkeypatch.context() as patch:
            patch.setattr(manager._runtime, "stop", slow_stop)
            stopping = asyncio.create_task(manager.stop_process("worker"))
            assert await asyncio.to_thread(entered.wait, 3)
            reading = asyncio.create_task(manager.list_processes())
            await asyncio.sleep(0)
            assert not reading.done()
            finish.set()
            assert "stopped" in await stopping
            assert await reading == {}
    finally:
        finish.set()
        await manager.close()
