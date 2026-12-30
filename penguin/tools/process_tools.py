"""Session-scoped shell tool service and background completion delivery."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import math
import os
import threading
import time
from contextvars import Context, copy_context
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.tools.process_runtime import ProcessRuntime

logger = logging.getLogger(__name__)
MIN_PROCESS_WAIT_MS = 5000
DEFAULT_EXECUTE_YIELD_MS = 3000
PROCESS_TOOL_NAMES = frozenset(
    {
        "execute_command",
        "process_start",
        "process_poll",
        "process_status",
        "process_write_stdin",
        "process_stop",
    }
)


def process_owner(context: dict[str, Any]) -> tuple[str, str]:
    """Resolve ownership from trusted execution context, never tool arguments."""
    return (
        str(context.get("session_id") or context.get("conversation_id") or ""),
        str(context.get("agent_id") or "agent"),
    )


def compute_process_id(owner: tuple[str, str], request_id: str) -> str:
    """Compute the deterministic process ID bound to ``(owner, request_id)``."""
    identity = json.dumps([owner, request_id])
    return "proc_" + hashlib.sha256(identity.encode()).hexdigest()[:24]


class ProcessTools:
    """Adapt shell tools onto a single runtime without sharing session cursors."""

    def __init__(self, runtime: ProcessRuntime) -> None:
        self.runtime = runtime
        atexit.register(self.cleanup)
        self._lock = threading.RLock()
        self._observed: set[str] = set()
        self._output_inflight: set[str] = set()
        self._pending: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self._listeners: dict[
            tuple[str, str],
            tuple[asyncio.AbstractEventLoop, Callable[..., Awaitable[None]], Context],
        ] = {}
        # Steps in progress per owner. A listener lives while its owner has a
        # step in progress or a running process, whichever ends later.
        self._steps: dict[tuple[str, str], int] = {}

    def bind(
        self, owner: tuple[str, str], emit: Callable[..., Awaitable[None]]
    ) -> None:
        """Bind an event sink for one step; pair every call with ``release``."""
        with self._lock:
            self._listeners[owner] = (asyncio.get_running_loop(), emit, copy_context())
            self._steps[owner] = self._steps.get(owner, 0) + 1

    def release(self, owner: tuple[str, str]) -> None:
        """End one step's binding; the sink stays while a process still runs."""
        with self._lock:
            remaining = self._steps.get(owner, 0) - 1
            if remaining > 0:
                self._steps[owner] = remaining
            else:
                self._steps.pop(owner, None)
            self._drop_idle_listener(owner)

    def _drop_idle_listener(self, owner: tuple[str, str]) -> None:
        """Remove the owner's sink when nothing can still emit to it (lock held)."""
        if owner in self._steps:
            return
        if any(
            record.owner == owner and record.process.poll() is None
            for record in list(self.runtime._processes.values())
        ):
            return
        self._listeners.pop(owner, None)

    def pending(self, owner: tuple[str, str]) -> list[dict[str, Any]]:
        """Peek at completion notices without claiming them."""
        with self._lock:
            return list(self._pending.get(owner, {}).values())

    def take_pending(self, owner: tuple[str, str]) -> list[dict[str, Any]]:
        """Claim the owner's completion notices; each is handed out once.

        A caller that cannot persist a claimed notice returns it with
        ``restore_pending`` so a later step delivers it.
        """
        with self._lock:
            notices = self._pending.pop(owner, {})
            self._observed.update(notices)
            return list(notices.values())

    def restore_pending(
        self, owner: tuple[str, str], notices: list[dict[str, Any]]
    ) -> None:
        """Return claimed notices that were not persisted."""
        with self._lock:
            for notice in notices:
                self._observed.discard(notice["process_id"])
                self._pending.setdefault(owner, {})[notice["process_id"]] = notice

    def acknowledge(self, owner: tuple[str, str], process_id: str) -> None:
        """Remove an observed completion notice without consuming process output."""
        with self._lock:
            self._observed.add(process_id)
            notices = self._pending.get(owner, {})
            notices.pop(process_id, None)
            if not notices:
                self._pending.pop(owner, None)

    def _on_event(self, kind: str, payload: dict[str, Any]) -> None:
        owner = (payload["session_id"], payload["agent_id"])
        with self._lock:
            if kind == "completed" and payload["process_id"] not in self._observed:
                self._pending.setdefault(owner, {})[payload["process_id"]] = payload
            listener = self._listeners.get(owner)
            if listener is not None and listener[0].is_closed():
                self._listeners.pop(owner, None)
                listener = None
            elif kind == "completed":
                # The sink is captured below; drop it if this was the last use.
                self._drop_idle_listener(owner)
        if listener is None:
            return
        loop, emit, bound_context = listener
        process_id = payload["process_id"]
        if kind == "output":
            with self._lock:
                if process_id in self._output_inflight:
                    return
                self._output_inflight.add(process_id)

        async def deliver() -> None:
            try:
                await emit(kind, payload)
            except Exception:
                logger.exception("Unable to deliver process event for %s", owner)
            finally:
                if kind == "output":
                    with self._lock:
                        self._output_inflight.discard(process_id)

        delivery = deliver()
        try:
            future = bound_context.copy().run(
                asyncio.run_coroutine_threadsafe, delivery, loop
            )
            # Observe cancellation/errors without blocking the pipe reader.
            future.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
        except RuntimeError:
            delivery.close()
            with self._lock:
                self._output_inflight.discard(process_id)
            logger.debug("Owning loop closed before process event delivery")

    def execute(
        self, name: str, arguments: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute a validated process operation within its owning session."""
        owner = process_owner(context)
        if name in {"execute_command", "process_start"}:
            return self._start(name, arguments, context, owner)
        process_id = str(arguments["process_id"])
        record = self.runtime._processes.get(process_id)
        if record is None:
            retired = self.runtime.retired_result(
                process_id,
                owner=owner,
                consumer_id=owner[1],
                request_id=context.get("tool_call_id"),
            )
            if retired is not None:
                if "process_status" in retired:
                    retired["action"] = name
                return retired
            return self.runtime._error(process_id, "unknown_process_id")
        if record.owner != owner:
            return self.runtime._error(process_id, "unknown_process_id")
        if name == "process_status":
            result = self.runtime.status(process_id)
            result["action"] = name
            return result
        if name == "process_write_stdin":
            result = self.runtime.write_stdin(
                process_id,
                arguments.get("text", ""),
                timeout_ms=arguments.get("timeout_ms", 1000),
                cancel_event=context.get("process_cancel_event"),
            )
            result["action"] = name
            return result
        if name == "process_stop":
            result = self.runtime.stop(
                process_id,
                mode=arguments.get("mode", "terminate"),
                timeout=float(arguments.get("timeout", 2)),
            )
            result["action"] = name
            return result
        wait_ms = arguments.get("wait_ms", 5000)
        if arguments.get("since_sequence") is None and 0 <= wait_ms <= 60000:
            wait_ms = max(MIN_PROCESS_WAIT_MS, wait_ms)
        result = self.runtime.poll(
            process_id,
            since_sequence=arguments.get("since_sequence"),
            wait_ms=wait_ms,
            max_chars=arguments.get("max_chars", 12000),
            consumer_id=owner[1],
            request_id=context.get("tool_call_id"),
            cancel_event=context.get("process_cancel_event"),
        )
        if result.get("process_status") == "exited":
            self.acknowledge(owner, process_id)
        result["action"] = name
        return result

    def _start(
        self,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any],
        owner: tuple[str, str],
    ) -> dict[str, Any]:
        stdin = arguments.get("stdin", False)
        if not isinstance(stdin, bool):
            return self.runtime._error("", "stdin must be a boolean")
        expected_long_running = arguments.get("expected_long_running", False)
        if not isinstance(expected_long_running, bool):
            return self.runtime._error(
                "", "expected_long_running must be a boolean"
            )
        timeout = arguments.get("timeout_seconds")
        if timeout is None and os.environ.get("PENGUIN_TOOL_TIMEOUT") is not None:
            timeout = float(os.environ["PENGUIN_TOOL_TIMEOUT"])
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            return self.runtime._error(
                "", "timeout_seconds must be finite and nonnegative"
            )
        default_yield_ms = DEFAULT_EXECUTE_YIELD_MS
        env_yield = os.environ.get("PENGUIN_EXEC_DEFAULT_YIELD_MS")
        if env_yield is not None:
            try:
                parsed_yield = int(env_yield.strip())
                if 0 <= parsed_yield <= 60000:
                    default_yield_ms = parsed_yield
            except ValueError:
                pass
        yield_ms = arguments.get("yield_time_ms", default_yield_ms)
        if not math.isfinite(yield_ms) or not 0 <= yield_ms <= 60000:
            return self.runtime._error("", "yield_time_ms must be between 0 and 60000")
        if arguments.get("max_chars", 12000) < 0:
            return self.runtime._error("", "max_chars must be nonnegative")
        cancellation = context.get("process_cancel_event")
        if cancellation is not None and cancellation.is_set():
            return {
                "action": name,
                "status": "cancelled",
                "result": "Cancelled before start",
            }
        request_id = context.get("tool_call_id")
        process_id = None
        if request_id:
            process_id = compute_process_id(owner, request_id)
        with self._lock:
            self._observed.intersection_update(self.runtime._processes)
            existing = self.runtime._processes.get(process_id) if process_id else None
            if existing is None:
                retired = (
                    self.runtime.retired_result(
                        process_id,
                        owner=owner,
                        command=arguments["command"],
                        consumer_id=owner[1],
                        request_id=request_id,
                    )
                    if process_id
                    else None
                )
                if retired is not None:
                    if name == "execute_command" and "process_status" in retired:
                        retired.update(
                            action="execute_command",
                            tool="execute_command",
                            timeout_seconds=timeout,
                        )
                    return retired
                started = self.runtime.start(
                    arguments["command"],
                    cwd=arguments.get("cwd") or context.get("directory"),
                    env=arguments.get("env"),
                    process_id=process_id,
                    owner=owner,
                    stdin=stdin,
                    timeout_seconds=timeout,
                    on_event=self._on_event,
                    expected_long_running=expected_long_running,
                )
                # The reader can report a timeout or nonzero exit before
                # start() returns. That command was dispatched. Poll its
                # existing handle for output and the regular command receipt.
                if started["status"] == "error" and (
                    name != "execute_command" or "process_status" not in started
                ):
                    return started
                process_id = started["process_id"]
                # Completion notices obey the same retention bound as handles.
                for pending_owner, notices in list(self._pending.items()):
                    for retired_id in set(notices).difference(self.runtime._processes):
                        del notices[retired_id]
                    if not notices:
                        del self._pending[pending_owner]
            elif existing.command != arguments["command"]:
                return self.runtime._error(
                    process_id, "tool_call_id reused with different command"
                )
            else:
                started = self.runtime._snapshot(
                    existing, output="", since_sequence=0, next_sequence=0
                )
        if name == "process_start":
            self.runtime.enable_notifications(process_id)
            return started
        cancellation = context.get("process_cancel_event")
        max_chars = arguments.get("max_chars", 12000)
        watchdog_env = os.getenv("PENGUIN_L0_WATCHDOG", "true").strip().lower()
        l0_watchdog_enabled = watchdog_env not in {"0", "false", "no", "off"}
        watchdog_aborted_reason: str | None = None

        if l0_watchdog_enabled and yield_ms > 150 and existing is None:
            from penguin.tools.process_watchdog import L0FatalReflex

            reflex = L0FatalReflex()
            deadline = time.monotonic() + (yield_ms / 1000.0)
            accumulated_output = ""
            result = None
            while True:
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000.0))
                slice_ms = min(100, remaining_ms)
                result = self.runtime.poll(
                    process_id,
                    since_sequence=None,
                    consumer_id=owner[1],
                    request_id=None,
                    wait_ms=slice_ms,
                    wait_for_exit=True,
                    max_chars=max_chars,
                    cancel_event=cancellation,
                )
                chunk_out = str(result.get("output") or "")
                if chunk_out:
                    accumulated_output += chunk_out
                if (
                    result.get("process_status") == "exited"
                    or (cancellation is not None and cancellation.is_set())
                ):
                    if accumulated_output and accumulated_output != str(
                        result.get("output") or ""
                    ):
                        result["output"] = accumulated_output
                        if accumulated_output not in str(result.get("result") or ""):
                            result["result"] = (
                                f"{result.get('result', '')}\n{accumulated_output}"
                            ).strip()
                    break
                if chunk_out:
                    verdict = reflex.evaluate(chunk_out)
                    if verdict.choice == "abort" and verdict.confidence >= 0.90:
                        watchdog_aborted_reason = verdict.reason
                        result = self.runtime.stop(process_id)
                        result["status"] = "aborted_by_watchdog"
                        result["watchdog_aborted"] = True
                        result["watchdog_tier"] = "L0"
                        result["watchdog_reason"] = verdict.reason
                        if accumulated_output:
                            result["output"] = accumulated_output + str(
                                result.get("output") or ""
                            )
                        result["result"] = (
                            f"{result.get('result', '')}\n"
                            f"[L0 Watchdog aborted doomed process: {verdict.reason}]"
                        ).strip()
                        break
                if time.monotonic() >= deadline:
                    if accumulated_output and not result.get("output"):
                        result["output"] = accumulated_output
                    break
            assert result is not None
            self.runtime.remember_request_reply(
                process_id,
                consumer_id=owner[1],
                request_id=request_id,
                reply=result,
            )
        else:
            result = self.runtime.poll(
                process_id,
                since_sequence=None,
                consumer_id=owner[1],
                request_id=request_id,
                wait_ms=yield_ms,
                wait_for_exit=True,
                max_chars=max_chars,
                cancel_event=cancellation,
            )

        if watchdog_aborted_reason is not None:
            self.acknowledge(owner, process_id)
        elif cancellation is not None and cancellation.is_set():
            result = self.runtime.stop(process_id)
            result["status"] = "cancelled"
        elif result.get("process_status") != "exited":
            self.runtime.enable_notifications(process_id)
        else:
            self.acknowledge(owner, process_id)
        result.update(
            action="execute_command", tool="execute_command", timeout_seconds=timeout
        )
        return result

    def close(self) -> dict[str, Any]:
        """Release an explicitly disposed owner, including its exit hook."""
        atexit.unregister(self.cleanup)
        return self.cleanup()

    def cleanup(self) -> dict[str, Any]:
        """Stop workers before clearing event sinks and pending notices."""
        result = self.runtime.cleanup()
        with self._lock:
            self._pending.clear()
            self._observed.clear()
            self._listeners.clear()
            self._steps.clear()
            self._output_inflight.clear()
        return result


__all__ = [
    "DEFAULT_EXECUTE_YIELD_MS",
    "PROCESS_TOOL_NAMES",
    "ProcessTools",
    "compute_process_id",
    "process_owner",
]
