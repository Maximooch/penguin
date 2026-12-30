"""Async-first dispatch for tools that own coroutine lifecycles."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from penguin.multi.diagnostics import private_tool_diagnostics
from penguin.multi.policy import AGENT_CONTROL_TOOLS
from penguin.security.tool_approval import ToolGrant, wait_for_tool_approval
from penguin.tools.browser_observations import is_browser_action
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.memory_tools import memory_identity
from penguin.tools.process_tools import PROCESS_TOOL_NAMES
from penguin.utils.profiling import profile_operation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.tools.tool_manager import ToolManager

logger = logging.getLogger(__name__)

# How long a cancelled process tool call waits for its worker to stop the
# process before returning. A stop escalates to SIGKILL within a few seconds.
PROCESS_CANCEL_GRACE_SECONDS = 10.0
DEFAULT_TOOL_THREAD_POOL_SIZE = 16
INFO_LOG_PREVIEW_CHARS = 240


@lru_cache(maxsize=1)
def get_sync_tool_executor() -> ThreadPoolExecutor:
    """Return a dedicated bounded thread pool for blocking sync tools.

    Keeps blocking filesystem, search, and subprocess waits off Python's
    default ``asyncio.to_thread`` executor so async event-loop work is not
    starved under concurrent tool waves.
    """
    raw = os.getenv("PENGUIN_TOOL_THREAD_POOL_SIZE", "").strip()
    try:
        workers = int(raw) if raw else DEFAULT_TOOL_THREAD_POOL_SIZE
    except ValueError:
        workers = DEFAULT_TOOL_THREAD_POOL_SIZE
    workers = max(2, min(workers, 64))
    return ThreadPoolExecutor(max_workers=workers, thread_name_prefix="penguin-tool")


async def _run_in_tool_pool(func: Any, *args: Any) -> Any:
    """Run a sync callable on the dedicated tool pool while preserving contextvars."""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(get_sync_tool_executor(), ctx.run, func, *args)


def _preview_for_log(value: Any, max_chars: int = INFO_LOG_PREVIEW_CHARS) -> str:
    text = str(value if value is not None else "")
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}... ({len(text)} chars)"


ASYNC_TOOL_NAMES = frozenset(
    {
        "delegate",
        "delegate_explore_task",
        "get_agent_status",
        "get_context_info",
        "memory_search",
        "pydoll_browser_interact",
        "pydoll_browser_navigate",
        "pydoll_browser_screenshot",
        "reindex_workspace",
        *AGENT_CONTROL_TOOLS,
        "send_message",
        "spawn_sub_agent",
        "sync_context",
        "wait_for_agents",
    }
)


class AsyncToolDispatcher:
    """Execute coroutine-backed tools on the caller's owning event loop."""

    def __init__(self, tool_manager: ToolManager) -> None:
        """Initialize a dispatcher for one ToolManager instance."""

        self._tool_manager = tool_manager

    def _build_call(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> Awaitable[Any]:
        """Build the selected async tool coroutine without scheduling it."""

        manager = self._tool_manager
        if tool_name in AGENT_CONTROL_TOOLS:
            return manager._execute_agent_control(tool_name, tool_input)
        tool_map: dict[str, Callable[[], Awaitable[Any]]] = {
            "memory_search": lambda: manager.perform_memory_search(
                tool_input["query"],
                tool_input.get("k", 5),
                tool_input.get("memory_type"),
                tool_input.get("categories"),
                context=memory_identity(context),
            ),
            "pydoll_browser_navigate": lambda: manager.execute_pydoll_browser_navigate(
                tool_input["url"]
            ),
            "pydoll_browser_interact": lambda: manager.execute_pydoll_browser_interact(
                tool_input["action"],
                tool_input["selector"],
                tool_input.get("selector_type", "css"),
                tool_input.get("text"),
            ),
            "pydoll_browser_screenshot": manager.execute_pydoll_browser_screenshot,
            "reindex_workspace": lambda: manager.reindex_workspace(
                tool_input.get("directory"),
                tool_input.get("force_full", False),
                tool_input.get("file_types"),
                context=memory_identity(context),
            ),
            "send_message": lambda: manager._execute_send_message(tool_input),
            "spawn_sub_agent": lambda: manager._execute_spawn_sub_agent(tool_input),
            "get_agent_status": lambda: manager._execute_get_agent_status(tool_input),
            "wait_for_agents": lambda: manager._execute_wait_for_agents(tool_input),
            "get_context_info": lambda: manager._execute_get_context_info(tool_input),
            "sync_context": lambda: manager._execute_sync_context(tool_input),
            "delegate": lambda: manager._execute_delegate(tool_input),
            "delegate_explore_task": lambda: manager._execute_delegate_explore_task(
                tool_input
            ),
        }
        return tool_map[tool_name]()

    async def execute(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> str | dict[str, Any]:
        """Resolve permissions on the event loop before starting any worker."""
        manager = self._tool_manager
        call = prepare_tool_call(manager, tool_name, tool_input, context)
        if isinstance(call, str):
            return call

        response = manager._permission_response(call.name, call.arguments, call.context)
        if response is not None:
            payload = json.loads(response) if isinstance(response, str) else response
            if payload.get("status") != "pending_approval" or not call.context.get(
                "session_id"
            ):
                return response
            if not await wait_for_tool_approval(payload):
                return call.denied("The permission request was rejected or expired.")

        grant = ToolGrant(manager, call, resumed=response is not None)
        if call.client is not None:
            with grant.consume(manager) as approved:
                if isinstance(approved, str):
                    return approved
                return await approved.client.execute(
                    approved.name, approved.arguments, approved.context
                )
        from penguin.tools.editing.observation import capture_edits

        with capture_edits() as edits:
            try:
                return await self._execute(grant)
            finally:
                core = getattr(manager, "_core", None)
                emit = getattr(core, "emit_ui_event", None)
                if edits and callable(emit):
                    from penguin.system.execution_context import (
                        get_current_execution_context,
                    )

                    execution = get_current_execution_context()
                    await emit(
                        "file_edit",
                        {
                            "session_id": call.context.get("session_id"),
                            "id": execution.tool_call_id if execution else None,
                            "action": call.name,
                            "changes": edits,
                        },
                    )

    async def _execute(self, grant: ToolGrant) -> str | dict[str, Any]:
        """Send the single-use grant directly to the owning worker or event loop."""
        manager = self._tool_manager
        canonical_name = grant.call.name
        if canonical_name == "browser_open_tab":
            from penguin.tools.browser_open import dispatch_open_tab

            return await dispatch_open_tab(
                grant.call.arguments,
                lambda: _run_in_tool_pool(manager._dispatch_granted, grant),
            )
        if canonical_name in PROCESS_TOOL_NAMES:
            cancellation = threading.Event()
            task = asyncio.create_task(
                _run_in_tool_pool(manager._dispatch_granted, grant, cancellation)
            )
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                cancellation.set()
                # The worker owns process cleanup; give it time to stop the
                # process, but do not hold the cancelled caller indefinitely.
                try:
                    await asyncio.wait_for(
                        asyncio.shield(task), PROCESS_CANCEL_GRACE_SECONDS
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "%s did not finish within %ss of cancellation; its worker "
                        "keeps running and still owns process cleanup",
                        canonical_name,
                        PROCESS_CANCEL_GRACE_SECONDS,
                    )
                except Exception:
                    logger.debug("Cancelled process tool failed", exc_info=True)
                raise
        if canonical_name not in ASYNC_TOOL_NAMES:
            return await _run_in_tool_pool(manager._dispatch_granted, grant)

        with (
            profile_operation(f"ToolManager.execute_tool_async.{canonical_name}"),
            grant.consume(manager) as call,
        ):
            if isinstance(call, str):
                return call
            requested_name = call.requested_name
            normalized_input = call.arguments
            private = private_tool_diagnostics(canonical_name)
            if is_browser_action(canonical_name):
                diagnostic_input = {"browser": "<private>"}
            elif private:
                diagnostic_input = {"child": "<private>"}
            else:
                diagnostic_input = manager._redact_tool_input_for_diagnostics(
                    canonical_name, normalized_input
                )
            logger.info(
                "Executing async tool: %s (canonical=%s) with input: %s",
                requested_name,
                canonical_name,
                diagnostic_input,
            )
            try:
                result = await self._build_call(
                    canonical_name, normalized_input, call.context
                )
                if is_browser_action(canonical_name):
                    manager.browser_observations.record(
                        canonical_name, call.context, result
                    )
                    logger.info("Tool %s completed (content omitted)", canonical_name)
                    return result
                if result is None or (isinstance(result, list) and not result):
                    result = {"result": "No results found or empty directory."}
                if private:
                    logger.info(
                        "Child tool %s completed (content omitted)", canonical_name
                    )
                    return result
                logger.info(
                    "Tool %s executed successfully (preview=%s)",
                    canonical_name,
                    _preview_for_log(result),
                )
                logger.debug("Tool %s full result: %s", canonical_name, result)
                return result
            except Exception as exc:
                if private:
                    logger.warning(
                        "Child tool failed tool=%s cause=%s",
                        canonical_name,
                        type(exc).__name__,
                    )
                    return {"error": f"Error executing tool {canonical_name}"}
                error_message = f"Error executing tool {canonical_name}: {exc}"
                logger.error(error_message)
                manager.log_error(
                    exc,
                    f"Error occurred while executing tool: {canonical_name}",
                )
                return {"error": error_message}


__all__ = [
    "ASYNC_TOOL_NAMES",
    "AsyncToolDispatcher",
    "get_sync_tool_executor",
]
