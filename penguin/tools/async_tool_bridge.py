"""Provider-neutral async background tool bridge over Penguin's ProcessRuntime.

Provides one client-side background-process state machine (``AsyncToolBridge``)
plus wire-format helpers for every major provider's async tool paradigm:

- **Anthropic Messages API (Opus 4.8+ / Claude 5+):**
  ``status: "running"`` + ``wait_20261101`` + late ``tool_result``.
- **OpenAI Responses API:**
  ``async: true`` on tool definitions + deferred ``function_call_output`` items
  submitted via ``previous_response_id``.
- **Google Gemini Live API:**
  ``behavior: "NON_BLOCKING"`` tool declarations + ``functionResponses`` with
  ``scheduling`` (``SILENT`` / ``WHEN_IDLE`` / ``INTERRUPT``).
- **OpenRouter / Chat Completions (DeepSeek, Mistral, xAI Grok, etc.):**
  Immediate ``ack`` tool result + structured ``role="user"`` late completion
  notifications at the next turn boundary (avoiding duplicate ``tool_call_id``
  400 errors).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import time
from typing import Any, Iterable, Literal, Optional

from penguin.tools.process_runtime import ProcessRuntime

__all__ = [
    "DEFAULT_ASYNC_TOOL_NAMES",
    "GeminiSchedulingMode",
    "AsyncProcessHandle",
    "AsyncToolBridge",
    "is_running_async_tool_message",
    "is_late_async_tool_message",
    "openai_async_tool_names_from_env",
    "format_openai_responses_deferred_outputs",
    "format_chat_completions_late_notification",
    "normalize_gemini_live_tools",
    "format_gemini_live_tool_response",
]

DEFAULT_ASYNC_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "execute_command",
        "process_start",
        "run_command",
        "bash",
    }
)

GeminiSchedulingMode = Literal["SILENT", "WHEN_IDLE", "INTERRUPT"]


def _message_status(message: dict[str, Any]) -> str:
    raw = message.get("status")
    if not raw and isinstance(message.get("metadata"), dict):
        meta = message["metadata"]
        raw = meta.get("tool_status") or meta.get("status")
    return str(raw or "").strip().lower()


def is_running_async_tool_message(message: dict[str, Any]) -> bool:
    """Return True when ``message`` is a non-terminal ``status='running'`` ack."""
    if _message_status(message) == "running":
        return True
    meta = message.get("metadata")
    return isinstance(meta, dict) and bool(meta.get("async_tool_running"))


def is_late_async_tool_message(message: dict[str, Any]) -> bool:
    """Return True when ``message`` is a deferred completion for an async tool."""
    meta = message.get("metadata")
    return isinstance(meta, dict) and bool(meta.get("async_tool_late_result"))


def openai_async_tool_names_from_env() -> set[str]:
    """Return tool names marked ``async: true`` for OpenAI Responses via env.

    Controlled by ``PENGUIN_OPENAI_ASYNC_TOOLS``:
    - ``"true"`` / ``"1"`` / ``"default"`` → ``DEFAULT_ASYNC_TOOL_NAMES``
    - comma-separated tool names → those exact names
    - unset / ``"false"`` / ``"0"`` → empty set (preserves default behavior)
    """
    raw = os.getenv("PENGUIN_OPENAI_ASYNC_TOOLS", "").strip()
    if not raw or raw.lower() in {"0", "false", "no", "off"}:
        return set()
    if raw.lower() in {"1", "true", "yes", "on", "default"}:
        return set(DEFAULT_ASYNC_TOOL_NAMES)
    return {part.strip() for part in raw.split(",") if part.strip()}


def format_openai_responses_deferred_outputs(
    messages: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build OpenAI Responses ``function_call_output`` items for late results."""
    items: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        if is_running_async_tool_message(msg):
            continue
        call_id = str(msg.get("tool_call_id") or "").strip()
        if not call_id:
            continue
        items.append(
            {
                "type": "function_call_output",
                "call_id": call_id,
                "output": str(msg.get("content") or ""),
            }
        )
    return items


def format_chat_completions_late_notification(
    message: dict[str, Any],
) -> dict[str, Any]:
    """Format a late async tool completion for Chat Completions / OpenRouter.

    Chat Completions rejects ``role="tool"`` messages whose ``tool_call_id``
    was already closed by an earlier ack turn. Converting late completions into
    a structured ``role="user"`` update preserves full context across DeepSeek,
    Mistral, xAI Grok, and OpenRouter without 400 adjacency errors.
    """
    call_id = str(message.get("tool_call_id") or "").strip() or "unknown"
    status = _message_status(message) or "completed"
    content = str(message.get("content") or "").strip()
    header = f"[Background tool {status}: call_id={call_id}]"
    body = f"{header}\n{content}" if content else header
    return {"role": "user", "content": body}


def normalize_gemini_live_tools(
    tools: Optional[Iterable[dict[str, Any]]],
    *,
    non_blocking_names: Optional[Iterable[str]] = None,
    default_non_blocking: bool = True,
) -> list[dict[str, Any]]:
    """Convert Penguin/OpenAI tool schemas into Gemini Live ``functionDeclarations``.

    Marks eligible tools with ``behavior: "NON_BLOCKING"`` per the Gemini Live
    API specification.
    """
    explicit_async = (
        {str(name).strip() for name in non_blocking_names if str(name).strip()}
        if non_blocking_names is not None
        else None
    )
    declarations: list[dict[str, Any]] = []
    for raw_tool in list(tools or []):
        if not isinstance(raw_tool, dict):
            continue
        fn = (
            raw_tool.get("function")
            if isinstance(raw_tool.get("function"), dict)
            else raw_tool
        )
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        decl: dict[str, Any] = {
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": fn.get("parameters")
            or raw_tool.get("input_schema")
            or {"type": "object", "properties": {}},
        }
        should_non_block = (
            bool(raw_tool.get("async") or fn.get("async"))
            or (explicit_async is not None and name in explicit_async)
            or (explicit_async is None and default_non_blocking)
        )
        if should_non_block:
            decl["behavior"] = "NON_BLOCKING"
        declarations.append(decl)
    if not declarations:
        return []
    return [{"functionDeclarations": declarations}]


def format_gemini_live_tool_response(
    message: dict[str, Any],
    *,
    name: Optional[str] = None,
    scheduling: GeminiSchedulingMode = "WHEN_IDLE",
) -> dict[str, Any]:
    """Build a Gemini Live ``session.send_tool_response`` payload for a tool message."""
    call_id = str(message.get("tool_call_id") or "").strip()
    tool_name = str(name or message.get("name") or "").strip()
    status = _message_status(message) or "completed"
    payload: dict[str, Any] = {
        "id": call_id,
        "name": tool_name,
        "response": {
            "status": status,
            "result": str(message.get("content") or ""),
            "scheduling": scheduling,
        },
    }
    return {"functionResponses": [payload]}


@dataclass
class AsyncProcessHandle:
    """Tracks one open async ``tool_use_id`` / ``call_id`` bound to ProcessRuntime."""

    tool_use_id: str
    process_id: str
    command: str
    started_at: float
    cursor: int = 0
    accumulated_output: str = ""


class AsyncToolBridge:
    """Provider-neutral background-process bridge over Penguin's ``ProcessRuntime``."""

    def __init__(
        self,
        runtime: ProcessRuntime,
        *,
        default_quick_wait_ms: int = 150,
        poll_slice_ms: int = 50,
    ) -> None:
        self.runtime = runtime
        self.default_quick_wait_ms = max(0, int(default_quick_wait_ms))
        self.poll_slice_ms = max(10, int(poll_slice_ms))
        self._open: dict[str, AsyncProcessHandle] = {}

    @property
    def open_tool_use_ids(self) -> list[str]:
        """Return currently open async tool call IDs."""
        return list(self._open)

    def has_open_processes(self) -> bool:
        """Return whether any background process is still running."""
        return bool(self._open)

    def _collect_snapshot(
        self,
        handle: AsyncProcessHandle,
        *,
        wait_ms: int = 0,
        wait_for_exit: bool = False,
    ) -> dict[str, Any]:
        polled = self.runtime.poll(
            handle.process_id,
            since_sequence=handle.cursor,
            wait_ms=wait_ms,
            wait_for_exit=wait_for_exit,
        )
        next_cursor = polled.get("next_sequence")
        if isinstance(next_cursor, int):
            handle.cursor = next_cursor
        chunk = str(polled.get("output") or "")
        if chunk:
            handle.accumulated_output += chunk
        return polled

    def _build_terminal_message(
        self,
        handle: AsyncProcessHandle,
        polled: dict[str, Any],
        *,
        is_late: bool,
    ) -> dict[str, Any]:
        returncode = polled.get("returncode")
        if returncode is None:
            returncode = polled.get("exit_code")
        failed = returncode not in (0, None) or bool(polled.get("error"))
        status = "failed" if failed else "completed"
        output = handle.accumulated_output.strip() or str(polled.get("result") or "")
        header = (
            f"process_id={handle.process_id} status={status} returncode={returncode}"
        )
        content = f"{header}\n{output}" if output else header
        return {
            "role": "tool",
            "tool_call_id": handle.tool_use_id,
            "status": status,
            "content": content,
            "metadata": {
                "process_id": handle.process_id,
                "returncode": returncode,
                "command": handle.command,
                "async_tool_late_result": is_late,
            },
        }

    async def start_async_process(
        self,
        tool_use_id: str,
        command: str,
        *,
        cwd: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        quick_wait_ms: Optional[int] = None,
    ) -> dict[str, Any]:
        """Start a command on ``ProcessRuntime`` and return terminal or running message."""
        started = await asyncio.to_thread(
            self.runtime.start,
            command,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
        )
        if started.get("error"):
            return {
                "role": "tool",
                "tool_call_id": tool_use_id,
                "status": "failed",
                "content": f"Failed to start command: {started['error']}",
            }

        process_id = str(started["process_id"])
        handle = AsyncProcessHandle(
            tool_use_id=tool_use_id,
            process_id=process_id,
            command=command,
            started_at=time.monotonic(),
        )
        wait_budget = (
            self.default_quick_wait_ms
            if quick_wait_ms is None
            else max(0, int(quick_wait_ms))
        )
        polled = await asyncio.to_thread(
            self._collect_snapshot,
            handle,
            wait_ms=wait_budget,
            wait_for_exit=True,
        )
        if str(polled.get("process_status") or "") == "exited":
            return self._build_terminal_message(handle, polled, is_late=False)

        self._open[tool_use_id] = handle
        preview = handle.accumulated_output.strip()
        running_content = (
            f"Background process started (process_id={process_id}, command={command!r}). "
            "You may continue other work or call `wait` to pause until it finishes."
        )
        if preview:
            running_content += f"\nInitial output:\n{preview}"
        return {
            "role": "tool",
            "tool_call_id": tool_use_id,
            "status": "running",
            "content": running_content,
            "metadata": {
                "process_id": process_id,
                "command": command,
                "async_tool_running": True,
            },
        }

    async def drain_completed_results(self) -> list[dict[str, Any]]:
        """Non-blocking poll returning late ``tool`` messages for any finished jobs."""
        completed_messages: list[dict[str, Any]] = []
        for tool_use_id in list(self._open):
            handle = self._open[tool_use_id]
            polled = await asyncio.to_thread(self._collect_snapshot, handle, wait_ms=0)
            if str(polled.get("process_status") or "") == "exited":
                self._open.pop(tool_use_id, None)
                completed_messages.append(
                    self._build_terminal_message(handle, polled, is_late=True)
                )
        return completed_messages

    async def handle_wait_tool(
        self,
        wait_tool_use_id: str,
        *,
        seconds: Optional[float] = None,
        max_wait_seconds: int = 600,
    ) -> list[dict[str, Any]]:
        """Wait until at least one open background process completes or budget elapses."""
        if not self._open:
            return [
                {
                    "role": "tool",
                    "tool_call_id": wait_tool_use_id,
                    "status": "completed",
                    "content": "No background processes are currently running.",
                }
            ]

        requested = float(seconds) if seconds is not None else float(max_wait_seconds)
        budget_s = max(0.05, min(requested, float(max_wait_seconds)))
        deadline = time.monotonic() + budget_s
        completed: list[dict[str, Any]] = []

        while time.monotonic() < deadline and self._open:
            completed = await self.drain_completed_results()
            if completed:
                break
            remaining_ms = int(max(1.0, (deadline - time.monotonic()) * 1000.0))
            sleep_ms = min(self.poll_slice_ms, remaining_ms)
            first_handle = next(iter(self._open.values()))
            polled = await asyncio.to_thread(
                self._collect_snapshot,
                first_handle,
                wait_ms=sleep_ms,
                wait_for_exit=True,
            )
            if str(polled.get("process_status") or "") == "exited":
                self._open.pop(first_handle.tool_use_id, None)
                completed.append(
                    self._build_terminal_message(first_handle, polled, is_late=True)
                )
                completed.extend(await self.drain_completed_results())
                break

        if not completed:
            completed = await self.drain_completed_results()

        if completed:
            done_ids = [msg["tool_call_id"] for msg in completed]
            wait_summary = (
                f"Wait completed: {len(completed)} background process(es) finished "
                f"({', '.join(done_ids)})."
            )
        else:
            still_running = ", ".join(self._open)
            wait_summary = (
                f"Wait elapsed ({budget_s:.2f}s); background process(es) still running: "
                f"{still_running}."
            )

        return [
            {
                "role": "tool",
                "tool_call_id": wait_tool_use_id,
                "status": "completed",
                "content": wait_summary,
            },
            *completed,
        ]
