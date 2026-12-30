"""Authenticated, read-only child progress for durable Link turns."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from penguin.multi.progress import read_progress
from penguin.multi.store import store_for
from penguin.web.services.chat_requests import (
    get_chat_request_store,
    request_fingerprint,
)
from penguin.web.services.session_admission import durable_payload

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from penguin.multi.progress import ProgressPage
    from penguin.multi.store import AgentStore
    from penguin.web.routes import MessageRequest
    from penguin.web.services.chat_requests import ChatRequestStore

__all__ = ["child_event_capabilities", "stream_child_events"]

logger = logging.getLogger(__name__)

_STREAM_SECONDS = 25.0
_POLL_SECONDS = 0.5


def child_event_capabilities() -> dict[str, Any]:
    """Advertise a bounded SSE feed, separate from tactical runtime events."""
    return {
        "version": 1,
        "method": "POST",
        "endpoint": "/api/v1/link/child-events",
        "request": "original_durable_chat",
        "cursor": "Last-Event-ID",
        "max_stream_seconds": _STREAM_SECONDS,
    }


def _page(
    receipts: ChatRequestStore,
    store: AgentStore,
    root: str,
    request_id: str,
    fingerprint: str,
    after: str | None,
) -> tuple[ProgressPage, bool]:
    # Read the receipt first. After the final response commits no new top-level
    # work can be registered; background descendants still have a live parent.
    state = receipts.receipt_state(root, request_id, fingerprint)
    if state is None:
        raise LookupError("Unknown child event stream")
    page = read_progress(store, root, fingerprint, after)
    return page, state == "accepted"


async def stream_child_events(
    core: Any, request: MessageRequest, after: str | None, *, follow: bool
) -> StreamingResponse:
    """Observe an accepted request without claiming, resubmitting or settling it."""
    execution = request.link_execution or request.external_subscription_execution
    root, request_id = request.session_id, request.client_message_id
    if (
        not request.durable_request
        or not root
        or not request_id
        or execution is None
        or not all(
            field.strip()
            for field in (execution.workspace_id, execution.user_id, execution.run_id)
        )
    ):
        raise HTTPException(404, "Unknown child event stream")
    store = store_for(core)
    if store is None:
        raise HTTPException(404, "Unknown child event stream")
    receipts = await asyncio.to_thread(get_chat_request_store, core)
    fingerprint = request_fingerprint(durable_payload(request))
    try:
        first = await asyncio.to_thread(
            _page, receipts, store, root, request_id, fingerprint, after
        )
    except LookupError:
        raise HTTPException(404, "Unknown child event stream") from None

    async def events() -> AsyncIterator[str]:
        page, accepted = first
        cursor = after
        deadline = time.monotonic() + _STREAM_SECONDS
        while True:
            for event in page.events:
                cursor = event["id"]
                data = json.dumps(event, separators=(",", ":"))
                yield f"id: {cursor}\nevent: {event['type']}\ndata: {data}\n\n"
            if time.monotonic() >= deadline:
                break
            if not page.more:
                if not follow or not (accepted or page.active):
                    break
                await asyncio.sleep(_POLL_SECONDS)
            try:
                page, accepted = await asyncio.to_thread(
                    _page, receipts, store, root, request_id, fingerprint, cursor
                )
            except LookupError:
                # Ownership disappeared during observation. Do not restart from
                # the beginning or continue with another request's cursor.
                break

    async def measured_events() -> AsyncIterator[str]:
        count = byte_count = 0
        try:
            async for frame in events():
                count += 1
                byte_count += len(frame.encode("utf-8"))
                yield frame
        finally:
            logger.info("subagent.events count=%d bytes=%d", count, byte_count)

    return StreamingResponse(
        measured_events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
