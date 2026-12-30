"""Bind tool dispatch to a durable Run without passing a database to Engine."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .actions import ActionBlocked, ActionJournal

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from penguin.project.storage import ProjectStorage
    from penguin.tools.runtime import ToolCall, ToolResult

__all__ = [
    "action_scope",
    "authorize_dispatch",
    "authorize_sync_dispatch",
    "current_dispatch",
    "dispatch_child",
    "dispatch_sync",
    "dispatch_tool",
    "reject_dispatch",
    "require_current_dispatch",
    "stop_actions",
    "tracking_actions",
]


@dataclass
class _Dispatch:
    journal: ActionJournal
    operation_id: str
    tool: str
    rejected: bool = False
    effect_started: bool = False


_JOURNAL: ContextVar[ActionJournal | None] = ContextVar("action_journal", default=None)
_DISPATCH: ContextVar[_Dispatch | None] = ContextVar("tool_dispatch", default=None)
logger = logging.getLogger(__name__)


def tracking_actions() -> bool:
    """Whether this context belongs to a durable worker."""
    return _JOURNAL.get() is not None


def stop_actions(reason: str) -> ActionBlocked:
    """Preserve the stop even across extension code that catches exceptions."""
    journal = _JOURNAL.get()
    if journal is not None:
        journal.stop_reason = journal.stop_reason or reason
    return ActionBlocked(reason)


def current_dispatch() -> _Dispatch | None:
    """Return the active server-controlled invocation, including in tool threads."""
    return _DISPATCH.get()


def reject_dispatch(*, editor: str | None = None) -> None:
    """Record a trusted permission or validation denial before any effect."""
    current = current_dispatch()
    if (
        current
        and not current.effect_started
        and (editor is None or editor == current.tool)
    ):
        current.rejected = True


def require_current_dispatch() -> None:
    """Fence a worker that waited behind a lock past cancellation or timeout."""
    current = current_dispatch()
    if current:
        with current.journal.storage._get_connection() as db:
            current.journal.require_dispatch(db, current.operation_id)


def authorize_dispatch(
    name: str, arguments: dict[str, Any], resources: list[str]
) -> None:
    """Recheck ownership after approval and bind the normalized target identities."""
    current = current_dispatch()
    if current:
        current.journal.authorize(current.operation_id, name, arguments, resources)


def authorize_sync_dispatch(
    name: str, arguments: dict[str, Any], context: dict[str, Any]
) -> None:
    """Recheck the resource identities on entry to the synchronous worker."""
    if current_dispatch() is not None:
        from penguin.security.tool_approval import approval_identity

        _, _, resources = approval_identity(name, arguments, context)
        authorize_dispatch(name, arguments, resources)


def dispatch_sync(
    name: str, arguments: dict[str, Any], invoke: Callable[[], Any]
) -> Any:
    """Journal direct manager calls that did not enter a provider scheduler."""
    journal = _JOURNAL.get()
    if journal is None or current_dispatch() or name == "ordered_tool_batch":
        return invoke()
    from penguin.tools.runtime import (
        ToolCall,
        hash_tool_output,
        tool_call_with_schedule_metadata,
        tool_status_from_output,
    )

    call = tool_call_with_schedule_metadata(
        ToolCall("direct", name, arguments, "internal")
    )
    op = journal.prepare(call)
    journal.dispatch(op)
    current = _Dispatch(journal, op, name)
    token = _DISPATCH.set(current)
    try:
        try:
            output = invoke()
        except BaseException:
            try:
                journal.finish(op)
            except ActionBlocked:
                logger.debug("Dispatch authority was revoked before settlement")
            raise
        journal.finish(
            op,
            status="error" if current.rejected else tool_status_from_output(output),
            result_digest=hash_tool_output(output),
            rejected=current.rejected,
        )
        return output
    finally:
        _DISPATCH.reset(token)


async def dispatch_child(
    child_id: str,
    name: str,
    arguments: dict[str, Any],
    invoke: Callable[[str, dict[str, Any]], Awaitable[Any]],
) -> Any:
    """Track resolved DAG steps without changing the values used by promises."""
    if not tracking_actions():
        return await invoke(name, arguments)
    from penguin.tools.runtime import ToolCall, execute_tool_calls_serially

    parent = current_dispatch()
    call = ToolCall(
        child_id,
        name,
        arguments,
        "internal",
        parent_call_id=parent.operation_id if parent else None,
    )
    raw: Any = None

    async def execute(_: ToolCall) -> Any:
        nonlocal raw
        raw = await invoke(name, arguments)
        return raw

    await execute_tool_calls_serially([call], execute)
    return raw


@asynccontextmanager
async def action_scope(storage: ProjectStorage, run_id: str) -> AsyncIterator[None]:
    """Register exactly one owner and fence its callbacks before returning."""
    journal = ActionJournal(storage, run_id)
    opening = asyncio.create_task(asyncio.to_thread(journal.acquire))
    try:
        await asyncio.shield(opening)
    except asyncio.CancelledError:
        try:
            await opening
        except ActionBlocked:
            logger.debug("Run stopped during action admission")
        else:
            await asyncio.to_thread(journal.release)
        raise
    active = _JOURNAL.set(journal)
    parent = _DISPATCH.set(None)
    try:
        yield
        await asyncio.to_thread(journal.check_completion)
    finally:
        _DISPATCH.reset(parent)
        _JOURNAL.reset(active)
        await asyncio.to_thread(journal.release)


async def dispatch_tool(
    call: ToolCall, invoke: Callable[[ToolCall], Awaitable[ToolResult]]
) -> ToolResult:
    """Persist intent and receipt on opposite sides of the executor boundary.

    The ordered batch is a container. Its validated children enter this same
    function individually. Unbound interactive calls retain their existing API.
    """
    journal = _JOURNAL.get()
    if journal is None or call.name == "ordered_tool_batch":
        return await invoke(call)
    try:
        operation_id = await asyncio.to_thread(journal.prepare, call)
        await asyncio.to_thread(journal.dispatch, operation_id)
    except ActionBlocked as exc:
        raise stop_actions(str(exc)) from exc
    except Exception as exc:
        # A storage error must not be flattened into a model-visible tool error.
        raise stop_actions("action_intent_unavailable") from exc
    dispatch = _Dispatch(journal, operation_id, call.name)
    token = _DISPATCH.set(dispatch)
    try:
        try:
            result = await invoke(replace(call, operation_id=operation_id))
        except BaseException as exc:
            # A hard process exit skips this path. The persisted dispatch marker
            # then drives the identical conservative decision during recovery.
            try:
                outcome = await asyncio.to_thread(
                    journal.finish, operation_id, rejected=dispatch.rejected
                )
            except ActionBlocked:
                logger.debug("Run stopped during action settlement")
            except Exception as settlement_error:
                stop = stop_actions("action_receipt_unavailable")
                if isinstance(exc, Exception):
                    raise stop from settlement_error
                logger.warning("Interrupted tool lost its receipt", exc_info=True)
            else:
                if outcome == "unknown" and isinstance(exc, Exception):
                    raise stop_actions("action_requires_review") from exc
            raise
        if dispatch.rejected:
            result = replace(result, status="error")
        elif call.effect not in {"read", "signal"} and result.status == "completed":
            from penguin.tools.runtime import tool_status_from_output

            status = tool_status_from_output(result.output)
            if status != "completed":
                result = replace(result, status=status)
        try:
            state = await asyncio.to_thread(
                journal.finish,
                operation_id,
                status=result.status,
                result_digest=hashlib.sha256(result.output.encode()).hexdigest(),
                # Even a successful external action can return a status-shaped
                # payload. Only the trusted gate knows dispatch was rejected.
                rejected=dispatch.rejected,
            )
        except ActionBlocked:
            raise
        except Exception as exc:
            raise stop_actions("action_receipt_unavailable") from exc
        return replace(result, operation_id=operation_id, action_state=state)
    finally:
        _DISPATCH.reset(token)
