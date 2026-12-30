"""Session-owned local notebook workers. No pickle or executable reply protocol."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.system.execution_context import get_current_execution_context_dict
from penguin.system.tool_environment import build_tool_environment, resolve_tool_cwd
from penguin.tools.process_tools import process_owner
from penguin.utils.notebook_worker import MAX_CELL_BYTES, MAX_FRAME_BYTES

if TYPE_CHECKING:
    from penguin.tools.windows_process_tree import WindowsJob

__all__ = ["NotebookKernels", "NotebookWorkerError"]

logger = logging.getLogger(__name__)
_Key = tuple[tuple[str, str], str]
_LIMIT = 4


class NotebookWorkerError(RuntimeError):
    """A cell did not complete with a trusted protocol response."""


def _terminate(process: subprocess.Popen[bytes], job: WindowsJob | None) -> None:
    """Interrupt a blocked pipe by ending the owned process group first."""
    try:
        if job is not None:
            job.terminate()
        elif os.name == "posix" and process.returncode is None:
            # Do not reap an exited group leader before signaling its descendants.
            os.killpg(process.pid, signal.SIGKILL)
        elif process.poll() is None:
            process.kill()
    except OSError:
        if process.poll() is None:
            process.kill()


def _cleanup(
    process: subprocess.Popen[bytes],
    job: WindowsJob | None,
    profile: tempfile.TemporaryDirectory[str],
) -> None:
    _terminate(process, job)
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        logger.error("Notebook worker did not stop after termination")
    finally:
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()
        if job is not None:
            job.close()
        profile.cleanup()


class _Kernel:
    def __init__(self, directory: str) -> None:
        profile = tempfile.TemporaryDirectory(
            prefix="penguin-ipython-", ignore_cleanup_errors=True
        )
        env = build_tool_environment()
        env.update(
            IPYTHONDIR=profile.name, TERM="dumb", NO_COLOR="1", RICH_NO_MARKUP="1"
        )
        command = [
            sys.executable,
            "-I",
            "-u",
            str(Path(__file__).with_name("notebook_worker.py")),
        ]
        options: dict[str, Any] = {
            "cwd": directory,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
        }
        self.job: WindowsJob | None = None
        try:
            if os.name == "nt":
                from penguin.tools.windows_process_tree import start_in_job

                self.process, self.job = start_in_job(command, env=env, **options)
            else:
                self.process = subprocess.Popen(
                    command, env=env, start_new_session=True, **options
                )
        except BaseException:
            profile.cleanup()
            raise
        self.close = weakref.finalize(self, _cleanup, self.process, self.job, profile)

    def evaluate(self, frame: bytes, token: str, deadline: float) -> str:
        """Send one cell. Never retry an exchange with an uncertain outcome."""
        process = self.process
        if process.stdin is None or process.stdout is None:
            raise NotebookWorkerError("Notebook pipes are unavailable.")
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            _terminate(process, self.job)

        delay = deadline - time.monotonic()
        if delay <= 0:
            raise TimeoutError
        watchdog = threading.Timer(delay, expire)
        watchdog.name = "notebook-expiry"
        watchdog.daemon = True
        watchdog.start()
        try:
            process.stdin.write(frame)
            process.stdin.flush()
            line = process.stdout.readline(MAX_FRAME_BYTES + 1)
        finally:
            watchdog.cancel()
            watchdog.join()
            if expired.is_set():
                raise TimeoutError
        if not line.endswith(b"\n") or len(line) > MAX_FRAME_BYTES:
            raise NotebookWorkerError("Notebook worker stopped before replying.")
        try:
            received = json.loads(line)
        except (ValueError, RecursionError):
            raise NotebookWorkerError("Invalid notebook worker response.") from None
        if (
            not isinstance(received, dict)
            or received.get("id") != token
            or not isinstance(received.get("output"), str)
        ):
            raise NotebookWorkerError("Mismatched notebook worker response.")
        return received["output"]


class NotebookKernels:
    """Keep four local namespaces per executor, isolated by owner and cwd."""

    def __init__(self) -> None:
        self._workers: OrderedDict[_Key, _Kernel] = OrderedDict()
        self._lock = threading.Lock()

    def run(self, code: str, directory: str, *, deadline: float) -> str:
        """Limit each invocation to the caller's namespace and deadline."""
        cwd = resolve_tool_cwd(None, default=directory)
        key = process_owner(get_current_execution_context_dict()), os.path.normcase(cwd)
        token = uuid4().hex
        if len(code) > MAX_CELL_BYTES:
            raise ValueError("Notebook cell exceeds the size limit.")
        frame = (
            json.dumps({"id": token, "code": code}, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        if len(frame) > MAX_CELL_BYTES:
            raise ValueError("Notebook cell exceeds the size limit.")
        if not self._lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError
        try:
            if time.monotonic() >= deadline:
                raise TimeoutError
            worker = self._workers.pop(key, None)
            if worker is None:
                if len(self._workers) == _LIMIT:
                    self._workers.popitem(last=False)[1].close()
                worker = _Kernel(cwd)
            try:
                result = worker.evaluate(frame, token, deadline)
            except BaseException:
                worker.close()
                raise
            self._workers[key] = worker
            return result
        finally:
            self._lock.release()

    def close(self) -> None:
        """Retire every private interpreter and its process group."""
        with self._lock:
            while self._workers:
                self._workers.popitem()[1].close()
