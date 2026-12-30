"""Async-first dispatch for tools that own coroutine lifecycles."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
from functools import lru_cache
import json
import logging
import os
import threading
from typing import TYPE_CHECKING, Any

from penguin.multi.policy import (
    SUBAGENT_TOOL_NAMES,
    disabled_subagent_result,
    subagents_enabled,
)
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
    return ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="penguin-tool"
    )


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
        "resume_sub_agent",
        "send_message",
        "spawn_sub_agent",
        "stop_sub_agent",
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
    ) -> Awaitable[Any]:
        """Build the selected async tool coroutine without scheduling it."""

        manager = self._tool_manager
        tool_map: dict[str, Callable[[], Awaitable[Any]]] = {
            "memory_search": lambda: manager.perform_memory_search(
                tool_input["query"],
                tool_input.get("k", 5),
                tool_input.get("memory_type"),
                tool_input.get("categories"),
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
            ),
            "send_message": lambda: manager._execute_send_message(tool_input),
            "spawn_sub_agent": lambda: manager._execute_spawn_sub_agent(tool_input),
            "stop_sub_agent": lambda: manager._execute_stop_sub_agent(tool_input),
            "resume_sub_agent": lambda: manager._execute_resume_sub_agent(tool_input),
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
        from penguin.runtime.action_execution import (
            authorize_dispatch,
            current_dispatch,
            reject_dispatch,
        )
        from penguin.security.tool_approval import (
            approval_identity,
            authorized_call,
            wait_for_tool_approval,
        )

        manager = self._tool_manager
        name = manager._canonical_tool_name(tool_name)
        if not manager.tool_capability_policy.allows(tool_name, name):
            reject_dispatch()
            return manager.tool_capability_policy.denial_json(tool_name)
        ctx = manager._merged_execution_context(context)
        if name in SUBAGENT_TOOL_NAMES and not subagents_enabled(ctx):
            reject_dispatch()
            return json.dumps(disabled_subagent_result(name))
        root = manager._resolve_file_root(ctx)
        for key in ("directory", "project_root", "workspace_root"):
            ctx.setdefault(key, root)
        ctx["directory"] = root
        if name == "ordered_tool_batch":
            try:
                tool_input = manager._normalize_ordered_batch_input(tool_input)
            except ValueError as exc:
                return json.dumps({"status": "error", "error": str(exc)})
        arguments = manager._normalize_tool_input_paths(
            tool_input if isinstance(tool_input, dict) else {}, root
        )
        if name in {"execute_command", "process_start"}:
            from penguin.security.tool_approval import normalize_process_launch

            arguments = normalize_process_launch(arguments, root)
        if name in {"conversation_search", "conversation_open"}:
            ctx, arguments = manager._archive_permission_input(ctx, arguments)
        _, _, resources = approval_identity(name, arguments, ctx)
        response = manager._permission_response(name, arguments, ctx)
        if response is not None:
            payload = json.loads(response) if isinstance(response, str) else response
            if payload.get("status") != "pending_approval" or not ctx.get("session_id"):
                reject_dispatch()
                return response
            if not await wait_for_tool_approval(response):
                reject_dispatch()
                return json.dumps(
                    {
                        "error": "permission_denied",
                        "tool": name,
                        "reason": "The permission request was rejected or expired.",
                    }
                )
        if current_dispatch() is not None:
            await asyncio.to_thread(authorize_dispatch, name, arguments, resources)
        with authorized_call(name, arguments, ctx, resources):
            from penguin.tools.providers.client import active_client_tools

            client = active_client_tools(manager)
            if client is not None and client.handles(name):
                return await client.execute(name, arguments, ctx)
            from penguin.tools.editing.observation import capture_edits

            with capture_edits() as edits:
                try:
                    return await self._execute(name, arguments, ctx)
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
                                "session_id": ctx.get("session_id"),
                                "id": execution.tool_call_id if execution else None,
                                "action": name,
                                "changes": edits,
                            },
                        )

    async def _execute(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> str | dict[str, Any]:
        """Execute a tool without blocking the caller's event loop."""

        manager = self._tool_manager
        requested_name = tool_name
        canonical_name = manager._canonical_tool_name(tool_name)
        if not manager.tool_capability_policy.allows(
            requested_name, canonical_name
        ):
            return manager.tool_capability_policy.denial_json(requested_name)
        effective_context = manager._merged_execution_context(context)
        if canonical_name in SUBAGENT_TOOL_NAMES and not subagents_enabled(
            effective_context
        ):
            return json.dumps(disabled_subagent_result(canonical_name))
        if canonical_name in PROCESS_TOOL_NAMES:
            cancellation = threading.Event()
            call_context = {**effective_context, "process_cancel_event": cancellation}
            task = asyncio.create_task(
                _run_in_tool_pool(
                    manager.execute_tool,
                    requested_name,
                    tool_input,
                    call_context,
                )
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
            return await _run_in_tool_pool(
                manager.execute_tool,
                requested_name,
                tool_input,
                context,
            )

        with profile_operation(f"ToolManager.execute_tool_async.{canonical_name}"):
            file_root = manager._resolve_file_root(effective_context)
            effective_context.setdefault("directory", file_root)
            effective_context.setdefault("project_root", file_root)
            effective_context.setdefault("workspace_root", file_root)
            normalized_input = manager._normalize_tool_input_paths(
                tool_input if isinstance(tool_input, dict) else {},
                file_root,
            )

            permission_response = manager._permission_response(
                canonical_name,
                normalized_input,
                effective_context,
            )
            if permission_response is not None:
                return permission_response

            diagnostic_input = manager._redact_tool_input_for_diagnostics(
                canonical_name,
                normalized_input,
            )
            logger.info(
                "Executing async tool: %s (canonical=%s) with input: %s",
                requested_name,
                canonical_name,
                diagnostic_input,
            )
            try:
                result = await self._build_call(canonical_name, normalized_input)
                if result is None or (isinstance(result, list) and not result):
                    result = {"result": "No results found or empty directory."}
                schedule_idx = getattr(manager, "schedule_search_indexing", None)
                if callable(schedule_idx):
                    schedule_idx(canonical_name, result)
                else:
                    manager.add_message_to_search(
                        {"role": "assistant", "content": f"Tool use: {canonical_name}"}
                    )
                    manager.add_message_to_search(
                        {"role": "user", "content": f"Tool result: {result}"}
                    )
                logger.info(
                    "Tool %s executed successfully (preview=%s)",
                    canonical_name,
                    _preview_for_log(result),
                )
                logger.debug("Tool %s full result: %s", canonical_name, result)
                return result
            except Exception as exc:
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
