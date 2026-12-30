"""One socket owns one authenticated RunMode invocation until disconnect."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from anyio import CancelScope
from fastapi import HTTPException, WebSocketDisconnect
from pydantic import ValidationError
from starlette.websockets import WebSocketState

from penguin.core_runtime.runmode_lifecycle import in_runmode_run
from penguin.project.clarification_policy import open_question
from penguin.runtime.clarification_view import public_question, shared_status
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.system.execution_context import get_current_execution_context
from penguin.tools.providers.mcp_service import mcp_web_scope
from penguin.web.middleware.auth import (
    accept_websocket,
    require_websocket_auth,
    websocket_approval_owner,
)
from penguin.web.schemas.task_execution import TaskStreamRequest
from penguin.web.services.task_execution import admit_launch

if TYPE_CHECKING:
    from fastapi import WebSocket

__all__ = ["stream_task"]

_log = logging.getLogger(__name__)
_MAX_FRAME_BYTES = 128 * 1024
_LAUNCH_TIMEOUT = 30
_SEND_TIMEOUT = 10
_FAILURES = frozenset(
    {
        "error",
        "failed",
        "provider_error",
        "provider_recoverable_error",
        "llm_empty_response_error",
    }
)
_PROGRESS = {
    "iteration",
    "max_iterations",
    "progress",
    "task_id",
    "project_id",
    "question_id",
    "run_id",
    "reason",
}
_RESULT = {
    "status",
    "iterations",
    "completion_type",
    "task_id",
    "project_id",
    "run_id",
    "submitted_for_review",
}


def _fields(data: Any, allowed: set[str]) -> dict[str, str | int | float]:
    if not isinstance(data, dict):
        return {}
    return {
        name: value
        for name, value in data.items()
        if name in allowed and isinstance(value, (str, int, float))
    }


async def _result(core: Any, result: dict[str, Any]) -> dict[str, Any]:
    """The final frame reports the actual outcome, including a suspended run."""
    status = result.get("status")
    data = _fields(result, _RESULT)
    if status in _FAILURES or result.get("error"):
        return {"event": "error", "data": {**data, "message": "Task execution failed."}}
    if isinstance(result.get("message"), str):
        data["message"] = result["message"][:32768]
    if status == "waiting_input" and result.get("task_id"):
        task = await core.project_manager.get_task_async(result["task_id"])
        pending = open_question(task) if task else None
        if pending and (
            not result.get("run_id") or pending.get("run_id") == result["run_id"]
        ):
            question = public_question(pending)
            if question.get("question"):
                data.update(_fields(question, {"question_id", "run_id"}))
    event = "complete" if status == "completed" else "result"
    return {"event": event, "data": data}


async def _send(socket: WebSocket, frame: dict[str, Any]) -> None:
    async with asyncio.timeout(_SEND_TIMEOUT):
        await socket.send_json(frame)


async def _invoke(
    socket: WebSocket, core: Any, launch: TaskStreamRequest, failed: asyncio.Event
) -> dict[str, Any]:
    async with admit_launch(core, launch) as admitted:

        async def notify(event: dict[str, Any]) -> None:
            # The legacy core also receives events from other sessions. It must
            # never route their progress or tool output through this socket.
            if (
                not in_runmode_run(core)
                or approval_owner() != admitted.owner
                or get_current_execution_context() != admitted.scope
                or failed.is_set()
            ):
                return
            if event.get("type") != "status":
                return
            status = event.get("status_type")
            if not isinstance(status, str):
                return
            data = shared_status(status, event.get("data"))
            try:
                await _send(socket, {"event": status, "data": _fields(data, _PROGRESS)})
            except (WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
                failed.set()

        result = await admitted.run(core, notify)
        return await _result(core, result)


async def _exchange(socket: WebSocket, core: Any, launch: TaskStreamRequest) -> int:
    """Watch the peer while work is running, then drain every owned task."""
    failed = asyncio.Event()
    work = asyncio.create_task(_invoke(socket, core, launch, failed))
    reader = asyncio.create_task(socket.receive())
    writer_failed = asyncio.create_task(failed.wait())
    owned = (work, reader, writer_failed)
    try:
        done, _ = await asyncio.wait(owned, return_when=asyncio.FIRST_COMPLETED)
        if reader in done:
            # A second launch never replaces an in-flight turn on this socket.
            return 1000 if reader.result()["type"] == "websocket.disconnect" else 1008
        if failed.is_set():
            return 1011
        await _send(socket, work.result())
        return 1000
    finally:
        for child in owned:
            if not child.done():
                child.cancel()
        # The ASGI server can cancel its request scope immediately on peer
        # disconnect. Do not pass a second cancellation through gather while
        # RunMode is settling its claim and releasing the transcript writer.
        with CancelScope(shield=True):
            await asyncio.gather(*owned, return_exceptions=True)


async def stream_task(socket: WebSocket, core: Any) -> None:
    """Authenticate before accepting one bounded text launch and its live statuses."""
    auth = await require_websocket_auth(socket)
    owner = websocket_approval_owner(socket, auth)
    await accept_websocket(socket)
    code = 1000
    try:
        async with asyncio.timeout(_LAUNCH_TIMEOUT):
            message = await socket.receive()
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        if not isinstance(text, str) or len(text.encode()) > _MAX_FRAME_BYTES:
            code = 1008
            return
        try:
            launch = TaskStreamRequest.model_validate_json(text)
            with approval_owner_scope(owner), mcp_web_scope(auth.get("method")):
                code = await _exchange(socket, core, launch)
        except (ValidationError, HTTPException) as exc:
            code = 1008
            await _send(
                socket,
                {
                    "event": "error",
                    "data": {
                        "status_code": getattr(exc, "status_code", 422),
                        "message": "RunMode request rejected.",
                    },
                },
            )
    except (WebSocketDisconnect, OSError, TimeoutError):
        code = 1011
    except Exception as exc:
        code = 1011
        _log.warning("RunMode socket ended unexpectedly (%s)", type(exc).__name__)
        try:
            await _send(socket, {"event": "error", "data": {"message": "Task failed."}})
        except (WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
            _log.debug("RunMode peer unavailable for final error")
    finally:
        if (
            socket.client_state == WebSocketState.CONNECTED
            and socket.application_state == WebSocketState.CONNECTED
        ):
            try:
                await socket.close(code=code)
            except (WebSocketDisconnect, OSError, RuntimeError):
                _log.debug("RunMode peer already closed")
