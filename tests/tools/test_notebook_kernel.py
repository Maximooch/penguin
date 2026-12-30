"""Real local IPython workers cannot retain another owner's namespace or host state."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest

from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.tool_manager import ToolManager
from penguin.utils.notebook import NotebookExecutor
from penguin.utils.notebook_worker import MAX_CELL_BYTES, MAX_OUTPUT_CHARS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[NotebookExecutor]:
    monkeypatch.delenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", raising=False)
    monkeypatch.delenv("PENGUIN_HOSTED", raising=False)
    previous = os.getcwd()
    target = NotebookExecutor(tmp_path)
    assert os.getcwd() == previous
    try:
        yield target
    finally:
        asyncio.run(target.close())


def test_cells_leave_parent_state_intact_and_keep_private_variables(
    tmp_path: Path, executor: NotebookExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = os.getcwd()
    streams = sys.stdin, sys.stdout, sys.stderr
    monkeypatch.setenv("NO_COLOR", "parent")
    (tmp_path / "subdir").mkdir()
    value = executor.execute_code(
        "import os, sys\nfrom pathlib import Path\n"
        "os.environ['NO_COLOR'] = 'child'\n"
        "os.chdir('subdir')\n"
        "answer = 'private-value'\n"
        "print(os.getpid())"
    )
    assert value.isdigit() and int(value) != os.getpid(), value
    assert executor.execute_code("print(answer)") == "private-value"
    assert executor.execute_code("print(Path.cwd())") == str(tmp_path)
    assert "cell failure" in executor.execute_code("raise ValueError('cell failure')")
    assert executor.execute_code("print(answer)") == "private-value"
    assert os.environ["NO_COLOR"] == "parent"
    assert (sys.stdin, sys.stdout, sys.stderr) == streams
    assert os.getcwd() == start


def test_scope_and_directory_changes_select_an_independent_kernel(
    tmp_path: Path, executor: NotebookExecutor
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    first = ExecutionContext(session_id="first")
    with execution_context_scope(first):
        assert "successfully" in executor.execute_code("answer = 42")
        assert (
            executor.execute_code("print('answer' in globals())", directory=str(other))
            == "False"
        )
    with execution_context_scope(ExecutionContext(session_id="second")):
        assert executor.execute_code("print('answer' in globals())") == "False"
        assert "successfully" in executor.execute_code("answer = 13")
    with execution_context_scope(first):
        assert executor.execute_code("print(answer)") == "42"


def test_worker_timeout_stops_cell_and_fresh_call_never_replays(
    tmp_path: Path, executor: NotebookExecutor
) -> None:
    assert "successfully" in executor.execute_code(
        "from pathlib import Path; import time"
    )
    worker = next(iter(executor._kernels._workers.values()))
    timed = executor.execute_code(
        "Path('began').write_text('once')\ntime.sleep(30)\nPath('finished').touch()",
        timeout_seconds=1,
    )
    assert json.loads(timed)["error"] == "timeout"
    assert (tmp_path / "began").read_text() == "once"
    assert not (tmp_path / "finished").exists()
    assert worker.process.poll() is not None
    assert worker.process.stdin.closed and worker.process.stdout.closed
    assert not executor._kernels._workers
    assert executor.execute_code("print('Path' in globals())") == "False"
    assert not (tmp_path / "finished").exists()


def test_worker_exit_does_not_replay_or_disable_next_cell(
    tmp_path: Path, executor: NotebookExecutor
) -> None:
    output = executor.execute_code(
        "import os\nwith open('visits', 'a') as f: f.write('x')\nos._exit(4)"
    )
    assert "unavailable" in output
    assert (tmp_path / "visits").read_text() == "x"
    assert executor.execute_code("print('next')") == "next"


def test_native_output_cannot_replace_reply_and_output_is_bounded(
    executor: NotebookExecutor,
) -> None:
    assert (
        executor.execute_code("import os\nos.write(1, b'raw')\nprint('你好')") == "你好"
    )
    result = executor.execute_code(f"print('x' * {2 * MAX_OUTPUT_CHARS})")
    assert len(result) <= MAX_OUTPUT_CHARS
    assert result.endswith("[Notebook output truncated]")
    assert "unavailable" in executor.execute_code("x" * MAX_CELL_BYTES)
    assert executor.execute_code("print('ok')") == "ok"


@pytest.mark.parametrize(
    "key", ["PENGUIN_ARCHIVE_PROTECT_COMMANDS", "PENGUIN_KERNEL_SANDBOX"]
)
def test_local_workers_are_unavailable_in_restricted_modes(
    key: str, executor: NotebookExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(key, "strict")
    assert "disabled" in executor.execute_code("raise AssertionError")
    assert "disabled" in executor.execute_shell("echo no")
    assert not executor._kernels._workers


def test_queued_or_expired_cells_never_start(
    tmp_path: Path,
    executor: NotebookExecutor,
) -> None:
    code = "from pathlib import Path; Path('late').touch()"
    with executor._kernels._lock, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(executor.execute_code, code, timeout_seconds=0)
        assert json.loads(future.result(timeout=2))["error"] == "timeout"
    assert not executor._kernels._workers
    assert not (tmp_path / "late").exists()


def test_tool_manager_uses_worker_and_restores_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_TOOL_TIMEOUT_CODE", "20")
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    notebook = manager.notebook_executor
    before = notebook.active_directory
    try:
        value = manager.execute_code("import os; print(os.getcwd())", cwd=str(tmp_path))
        assert value == str(tmp_path)
        assert notebook.active_directory == before
        assert manager._abandoned_code_thread is None
        assert not any(
            thread.name == "notebook-expiry" for thread in threading.enumerate()
        )
    finally:
        asyncio.run(notebook.close())
