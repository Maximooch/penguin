"""Bounded idle continuation and recovery for explicitly authorized session goals."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
from typing import TYPE_CHECKING, Any

from penguin.core_runtime import goal_authorization, process_lifecycle
from penguin.core_runtime.session_goal_store import get_session_goal_lock
from penguin.core_runtime.session_goals import GoalError
from penguin.system.session_paths import is_session_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from penguin.daemon.state import Layout

__all__ = [
    "GoalSupervisor",
    "confirmed_dead_owner",
    "goal_owner_host",
    "has_unsettled_tools",
    "maybe_continue_goal_if_idle",
]

logger = logging.getLogger(__name__)
_POLL_SECONDS = 2.0


def goal_owner_host() -> str:
    """A Linux PID is meaningful only in its originating PID namespace."""
    host = socket.gethostname()
    if os.name == "posix":
        try:
            namespace = os.readlink("/proc/self/ns/pid")
        except OSError:
            return host
        return f"{host}/{namespace}"
    return host


def confirmed_dead_owner(owner: object) -> bool:
    """Never recover a legacy, remote, inaccessible, live or reused PID."""
    if not isinstance(owner, str):
        return False
    identity, _, address = owner.rpartition("@")
    host, _, text = address.rpartition(":")
    if (
        not re.fullmatch("goalowner_[0-9a-f]{32}", identity)
        or host != goal_owner_host()
        or not re.fullmatch("[0-9]{1,10}", text)
    ):
        return False
    pid = int(text)
    if not 0 < pid <= 2**31 - 1 or pid == os.getpid():
        return False
    if os.name == "nt":
        # Windows os.kill(pid, 0) can terminate the target process.
        import psutil

        try:
            return not psutil.pid_exists(pid)
        except (psutil.Error, OSError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def has_unsettled_tools(session: Any) -> bool:
    """Avoid repeating a write whose outcome was lost during a crash."""
    unfinished = {
        "pending",
        "running",
        "started",
        "in_progress",
        "requires_approval",
        "awaiting_approval",
    }
    declared: set[str] = set()
    results: set[str] = set()

    def observe(record: Any, key: str, *, is_result: bool = False) -> bool:
        if not isinstance(record, dict):
            return False
        call_id = record.get(key)
        status = record.get("status", "")
        if (
            not isinstance(call_id, str)
            or not call_id.strip()
            or not isinstance(status, str)
        ):
            return False
        if is_result and status.strip().lower() not in unfinished:
            results.add(call_id)
        else:
            declared.add(call_id)
        return True

    for call in session.tool_call_records:
        if not observe(call, "call_id"):
            return True
    for result in session.tool_result_records:
        if not observe(result, "call_id", is_result=True):
            return True
    for message in session.messages:
        if not isinstance(message.metadata, dict):
            return True
        if message.role == "assistant":
            calls = message.metadata.get("tool_calls") or []
            if not isinstance(calls, list) or not all(
                observe(call, "id") for call in calls
            ):
                return True
        elif message.role == "tool" and not observe(
            message.metadata, "tool_call_id", is_result=True
        ):
            return True
    return bool(declared - results)


async def maybe_continue_goal_if_idle(
    core: Any, session_id: str, *, run_mode_factory: Callable[..., Any] | None = None
) -> dict[str, Any] | None:
    """Try one idle attempt. The runtime checks authority again under its lock."""
    from penguin.core_runtime.session_goal_runtime import (
        GoalRunConflictError,
        GoalRunNotFoundError,
        GoalRunStateError,
        run_session_goal,
    )

    if (
        not is_session_id(session_id)
        or session_id in process_lifecycle.busy_session_ids(core)
        or get_session_goal_lock(core, session_id).locked()
        or process_lifecycle.get_session_request_gate(core, session_id).locked()
        or getattr(core, "_goal_supervisor_stopping", False)
    ):
        return None
    options = {"run_mode_factory": run_mode_factory} if run_mode_factory else {}
    try:
        return await run_session_goal(core, session_id, continuation=True, **options)
    except (GoalRunConflictError, GoalRunNotFoundError, GoalRunStateError):
        return None


class GoalSupervisor:
    """One task per eligible session. A sweep never queues behind busy work."""

    def __init__(self, core: Any, layout: Layout) -> None:
        self.core = core
        self.layout = layout
        self.paused = False
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.core._goal_supervisor_stopping = False

    async def _attempt(self, session_id: str) -> None:
        from penguin.core_runtime.session_goal_runtime import GoalRunError

        try:
            await maybe_continue_goal_if_idle(self.core, session_id)
        except (GoalError, GoalRunError, OSError, ValueError) as exc:
            logger.warning("Goal continuation unavailable (%s)", type(exc).__name__)

    async def sweep(self) -> None:
        """Poll only private enrollments, without walking the session archive."""
        if self.paused:
            return
        sessions = await asyncio.to_thread(
            lambda: tuple(goal_authorization.pending_sessions(self.layout))
        )
        for session_id in sessions:
            if self.paused or self.core._goal_supervisor_stopping:
                return
            if session_id in self.tasks:
                continue
            task = asyncio.create_task(
                self._attempt(session_id), name=f"penguin-goal-{session_id}"
            )
            self.tasks[session_id] = task
            task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        for session_id, current in tuple(self.tasks.items()):
            if current is task:
                del self.tasks[session_id]
                break
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Goal continuation failed (%s)", type(error).__name__)

    async def run(self) -> None:
        """Resume eligible work until the hosting daemon begins shutdown."""
        while not self.core._goal_supervisor_stopping:
            await self.sweep()
            await asyncio.sleep(_POLL_SECONDS)

    def begin_shutdown(self) -> None:
        """Stop admitting attempts as soon as the gateway starts draining."""
        self.core._goal_supervisor_stopping = True

    async def stop(self) -> None:
        """Checkpoint interrupted work before the daemon closes session stores."""
        self.begin_shutdown()
        workers = tuple(self.tasks.values())
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
