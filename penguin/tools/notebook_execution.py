"""Local notebook invocation and compatibility handling for injected executors."""

from __future__ import annotations

import json
import logging
import os
import threading
from contextvars import copy_context
from typing import Any

from penguin.utils.notebook import NotebookExecutor, notebook_denial

__all__ = ["execute_cell"]

logger = logging.getLogger(__name__)


def _timeout() -> int:
    value = os.getenv(
        "PENGUIN_TOOL_TIMEOUT_CODE", os.getenv("PENGUIN_TOOL_TIMEOUT", "300")
    )
    try:
        seconds = int(value)
    except ValueError:
        logger.warning("Invalid notebook timeout. Using the default.")
        return 300
    return max(0, min(seconds, int(threading.TIMEOUT_MAX)))


def execute_cell(manager: Any, code: str, cwd: str | None) -> str:
    """Call Penguin's process-backed executor, or an explicitly injected runner."""
    denied = notebook_denial(manager)
    if denied:
        return denied
    timeout = _timeout()
    directory = cwd or manager._file_root
    executor = manager.notebook_executor
    if isinstance(executor, NotebookExecutor):
        return executor.execute_code(code, directory=directory, timeout_seconds=timeout)
    return _run_extension(manager, executor, code, directory, timeout)


def _run_extension(
    manager: Any, executor: Any, code: str, directory: str, timeout: int
) -> str:
    """Block repeat calls until a timed-out custom in-process executor returns."""
    previous_thread = manager._abandoned_code_thread
    if previous_thread is not None:
        if previous_thread.is_alive():
            return json.dumps(
                {
                    "error": "code_execution_busy",
                    "tool": "code_execution",
                    "reason": "A timed-out custom execution is still running.",
                }
            )
        manager._abandoned_code_thread = None

    result = ""

    def run() -> None:
        nonlocal result
        try:
            with manager._code_execution_lock:
                previous = getattr(executor, "active_directory", None)
                executor.active_directory = directory
                try:
                    result = executor.execute_code(code)
                finally:
                    executor.active_directory = previous
        except Exception as exc:
            logger.warning("Notebook extension failed (%s)", type(exc).__name__)
            result = json.dumps({"error": "execution_failed", "tool": "code_execution"})

    thread = threading.Thread(target=copy_context().run, args=(run,), daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        manager._abandoned_code_thread = thread
        return json.dumps(
            {
                "error": "timeout",
                "tool": "code_execution",
                "timeout_seconds": timeout,
            }
        )
    return result or ""
