"""Deadline and cancellation boundary for a blocking browser-harness navigation."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.system.tool_environment import build_tool_environment

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.tools.browser_harness_tools import BrowserHarnessAdapter
    from penguin.tools.windows_process_tree import WindowsJob

__all__ = ["dispatch_open_tab", "open_tab_bounded"]

logger = logging.getLogger(__name__)
_MAX_BYTES = 64 * 1024
_MAX_MESSAGES = 8
_NEXT_STEP = (
    "Inspect browser_page_info or browser_harness_screenshot before opening "
    "another tab. Do not vary the timeout and retry."
)
_INHERITED = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SYSTEMROOT",
        "WINDIR",
        "HOME",
        "USERPROFILE",
        "TEMP",
        "TMP",
        "TMPDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
    }
)
_ACTIVE: contextvars.ContextVar[_Attempt | None] = contextvars.ContextVar(
    "browser_open_attempt", default=None
)


def _worker_command() -> list[str]:
    """Run the installed worker with no import path from the selected checkout."""
    worker = Path(__file__).resolve().with_name("browser_open_worker.py")
    return [sys.executable, "-I", "-u", str(worker)]


def _stop_process_group(process: subprocess.Popen[str]) -> None:
    """Avoid signaling a group whose reaped leader's PID has been recycled."""
    if process.returncode is not None:
        try:
            os.kill(process.pid, 0)
        except ProcessLookupError:
            pass  # Only the original descendants may still occupy this group.
        except PermissionError:
            return
        else:
            return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # The worker exited as the deadline fired.


class _Worker:
    """Own exactly one launcher or navigation process tree."""

    def __init__(self, environment: dict[str, str]) -> None:
        env = {
            key: value
            for key, value in build_tool_environment().items()
            if key.upper() in _INHERITED
        }
        env.update(environment)
        options = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "cwd": str(Path(sys.executable).absolute().parent),
            "text": True,
            "encoding": "ascii",
        }
        self.lock = threading.Lock()
        self.closed = False
        self.job: WindowsJob | None = None
        if os.name == "nt":
            from penguin.tools.windows_process_tree import start_in_job

            self.process, self.job = start_in_job(
                _worker_command(),
                env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,
                **options,
            )
        else:
            self.process = subprocess.Popen(
                _worker_command(), env=env, start_new_session=True, **options
            )

    def request_stop(self) -> None:
        """Keep process reaping off the request thread, including on cancellation."""

        def retire() -> None:
            try:
                self.stop()
            except OSError as exc:
                logger.warning("Browser worker cleanup failed (%s)", type(exc).__name__)

        threading.Thread(
            target=retire, daemon=True, name="penguin-browser-retire"
        ).start()

    def stop(self, *, daemon_ready: bool = False) -> None:
        """Stop descendants on failure. A successful launcher transfers ownership."""
        with self.lock:
            if self.closed:
                return
            if self.job is not None:
                if daemon_ready:
                    self.job.release_daemon()
                elif self.process.poll() is None:
                    # Store Python can broker descendants outside the Job.
                    # Retain their creation-checked identities before termination.
                    self.job.observe_children(self.process)
                    self.job.terminate()
                else:
                    self.job.close()
            elif not daemon_ready:
                _stop_process_group(self.process)
            self.closed = True


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("Expected a numeric timeout")
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 < seconds <= threading.TIMEOUT_MAX:
        raise ValueError("Expected a positive, finite timeout")
    return seconds


class _Finished(Exception):
    """The caller has already received the final state."""


class _Attempt:
    """A single deadline, including async executor queue and helper lock waits."""

    def __init__(self, timeout: float, operation_timeout: float | None) -> None:
        self.started = time.monotonic()
        self.timeout = _seconds(timeout)
        self.limit = (
            self.timeout if operation_timeout is None else _seconds(operation_timeout)
        )
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.worker: _Worker | None = None
        self.state: dict[str, Any] = {"phase": "queue", "page_info": {}}
        self.result: dict[str, Any] = {}

    def remaining(self) -> float:
        return max(0.0, self.limit - (time.monotonic() - self.started))

    def update(self, **fields: Any) -> None:
        with self.lock:
            if self.done.is_set():
                raise _Finished
            if not self.remaining():
                raise TimeoutError
            self.state.update(fields)

    def finish(self, status: str, **fields: Any) -> dict[str, Any]:
        with self.lock:
            if self.done.is_set():
                return self.result
            elapsed = time.monotonic() - self.started
            if status == "completed" and elapsed >= self.limit:
                status = "timeout"
                fields = {}
            result = {
                **self.state,
                **fields,
                "backend": "browser-harness",
                "status": "error" if status == "timeout" else status,
                "timeout": self.timeout,
                "operation_timeout": self.limit,
                "elapsed_seconds": round(elapsed, 4),
            }
            if status in {"timeout", "cancelled"}:
                result.update(
                    error=status, timed_out=status == "timeout", next_step=_NEXT_STEP
                )
            self.result = result
            worker = self.worker
            self.done.set()
        if worker is not None:
            worker.request_stop()
        logger.info(
            "browser.open_tab status=%s phase=%s timeout=%.3f "
            "operation_timeout=%.3f elapsed_seconds=%.4f",
            status,
            result["phase"],
            self.timeout,
            self.limit,
            elapsed,
        )
        return result


def _run_phase(attempt: _Attempt, request: dict[str, Any]) -> dict[str, Any]:
    """Accept a bounded progress stream. Only the parent controls the deadline."""
    payload = json.dumps(request, allow_nan=False) + "\n"
    if len(payload) > _MAX_BYTES:
        raise ValueError("Browser request too large")
    worker = _Worker(request["environment"])
    process = worker.process
    try:
        with attempt.lock:
            if attempt.done.is_set():
                raise _Finished
            attempt.worker = worker
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(payload)
        process.stdin.close()
        for _ in range(_MAX_MESSAGES):
            line = process.stdout.readline(_MAX_BYTES + 1)
            if not line.endswith("\n") or len(line) > _MAX_BYTES:
                raise ValueError("Invalid browser worker response")
            packet = json.loads(line)
            if not isinstance(packet, dict):
                raise ValueError("Invalid browser worker response")
            if packet.get("error") == "timeout":
                raise TimeoutError
            if packet.get("error") == "unavailable":
                raise ModuleNotFoundError("browser-harness")
            if packet.get("error"):
                raise RuntimeError("Browser helper returned an error")
            if packet.pop("done", False):
                if process.wait(timeout=attempt.remaining()) != 0:
                    raise RuntimeError("Browser worker failed")
                if request["phase"] == "startup":
                    if packet.get("ready") is not True:
                        raise ValueError("Browser startup was not acknowledged")
                    with attempt.lock:
                        if attempt.done.is_set():
                            raise _Finished
                        worker.stop(daemon_ready=True)
                return packet
            attempt.update(**packet)
        raise ValueError("Too many worker messages")
    finally:
        worker.stop()
        with attempt.lock:
            attempt.worker = None
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()
        process.wait(timeout=2)


def _navigate(
    attempt: _Attempt,
    adapter: BrowserHarnessAdapter,
    url: str,
    wait: bool,
    helpers_lock: threading.RLock,
) -> None:
    try:
        attempt.update(phase="lock")
        while not helpers_lock.acquire(timeout=min(attempt.remaining(), 0.05)):
            attempt.update(phase="lock")
        try:
            attempt.update(phase="startup")
            environment = adapter._base_env()
            identity = adapter.identity()
            _run_phase(attempt, {"phase": "startup", "environment": environment})
            if adapter.started_by_penguin:
                adapter.ownership_store.record_started(identity)
            attempt.update(phase="new_tab")
            outcome = _run_phase(
                attempt,
                {
                    "phase": "open",
                    "environment": environment,
                    "url": url,
                    "wait": wait,
                    "timeout": attempt.timeout,
                },
            )
            if outcome.get("page_info"):
                attempt.update(page_info=outcome["page_info"])
            if outcome.get("load_timeout"):
                attempt.finish("timeout", phase="load")
                return
        finally:
            helpers_lock.release()
        attempt.update(phase="domain_skills")
        page = outcome.get("page_info") or {}
        skills = adapter.domain_skill_matches(page.get("url") or url)
        attempt.finish(
            "completed",
            result="Opened browser tab",
            phase="complete",
            identity=identity,
            domain_skills=skills,
        )
    except _Finished:
        return
    except (TimeoutError, subprocess.TimeoutExpired):
        attempt.finish("timeout")
    except ModuleNotFoundError:
        attempt.finish(
            "error",
            error=(
                "browser-harness is not installed in Penguin's Python environment. "
                "Install it from its source tree before opening a tab."
            ),
        )
    except Exception as exc:
        if attempt.done.is_set():
            return
        logger.warning("Browser worker failed (%s)", type(exc).__name__)
        attempt.finish("error", error="Browser helper failed", next_step=_NEXT_STEP)


def _invalid() -> dict[str, Any]:
    return {
        "status": "error",
        "error": "timeout and operation_timeout must be positive finite seconds",
    }


def open_tab_bounded(
    adapter: BrowserHarnessAdapter,
    url: str,
    wait: bool,
    timeout: float,
    operation_timeout: float | None,
    helpers_lock: threading.RLock,
) -> dict[str, Any]:
    """Bound synchronous callers even when startup, load or page inspection hangs."""
    try:
        attempt = _ACTIVE.get() or _Attempt(timeout, operation_timeout)
    except (ValueError, OverflowError):
        return _invalid()
    if attempt.done.is_set():
        return attempt.result
    context = contextvars.copy_context()
    threading.Thread(
        target=context.run,
        args=(_navigate, attempt, adapter, url, wait, helpers_lock),
        daemon=True,
        name="penguin-browser-open",
    ).start()
    if not attempt.done.wait(attempt.remaining()):
        return attempt.finish("timeout")
    return attempt.result


async def dispatch_open_tab(
    arguments: dict[str, Any], dispatch: Callable[[], Awaitable[Any]]
) -> Any:
    """Cancel the worker even if the web client disconnects during a blocking call."""
    try:
        attempt = _Attempt(
            arguments.get("timeout", 15.0), arguments.get("operation_timeout")
        )
    except (ValueError, OverflowError):
        return _invalid()
    token = _ACTIVE.set(attempt)
    try:
        return await asyncio.wait_for(dispatch(), timeout=attempt.remaining())
    except asyncio.TimeoutError:
        return attempt.finish("timeout")
    except asyncio.CancelledError:
        attempt.finish("cancelled")
        raise
    finally:
        _ACTIVE.reset(token)
