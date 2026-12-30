"""Request-scoped observation of successfully committed canonical edits."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

__all__ = [
    "action_edit_scope",
    "capture_edits",
    "observe_action_edits",
    "record_edits",
]

logger = logging.getLogger(__name__)

_EDITS: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "committed_edits", default=None
)
_Sink = Callable[[str, dict[str, Any]], Awaitable[None]]
_ACTION_EDITS: ContextVar[_Sink | None] = ContextVar("action_edit_sink", default=None)
MAX_DIFF_BYTES = 128 * 1024
MAX_DIFF_FILES = 16
MAX_TOTAL_BYTES = 256 * 1024


@contextmanager
def action_edit_scope(send: _Sink) -> Iterator[None]:
    """Route legacy action observations only to the active editor connection."""
    token = _ACTION_EDITS.set(send)
    try:
        yield
    finally:
        _ACTION_EDITS.reset(token)


@asynccontextmanager
async def observe_action_edits(action_id: str, action: str) -> AsyncIterator[None]:
    """Associate legacy worker commits with the exact action and trusted session."""
    send = _ACTION_EDITS.get()
    if send is None:
        yield
        return
    from penguin.system.execution_context import get_current_execution_context

    context = get_current_execution_context()
    if context is None or not context.session_id:
        yield
        return
    with capture_edits() as edits:
        yield
    if edits:
        try:
            await send(
                "file_edit",
                {
                    "session_id": context.session_id,
                    "id": action_id,
                    "action": action,
                    "changes": edits,
                },
            )
        except Exception:
            # Publication already succeeded. Do not encourage a duplicate edit.
            logger.warning(
                "Could not deliver a committed edit observation", exc_info=True
            )


@contextmanager
def capture_edits() -> Iterator[list[dict[str, Any]]]:
    """Capture existing transaction snapshots without extra filesystem reads."""
    edits: list[dict[str, Any]] = []
    token = _EDITS.set(edits)
    try:
        yield edits
    finally:
        _EDITS.reset(token)


def _images(change: dict[str, Any], limit: int) -> tuple[bytes, bytes] | None:
    """Recover the actual byte images, including retained CRLF line endings."""
    before = change.get("snapshot")
    new = change.get("new_content")
    if not isinstance(new, str) or len(new) > limit or before is None:
        return None
    original = before.data or b""
    if len(original) + len(new) > limit:
        return None
    encoded = change.get("move_source", before).encode(new)
    if (
        len(original) + len(encoded) > limit
        or b"\x00" in encoded
        or b"\x00" in original
    ):
        return None
    return original, encoded


def record_edits(changes: list[dict[str, Any]]) -> None:
    """Report complete committed images only, within a per-dispatch byte budget."""
    target = _EDITS.get()
    if target is None:
        return
    remaining = MAX_TOTAL_BYTES - sum(
        len((record.get(key) or "").encode())
        for record in target
        for key in ("old_text", "new_text")
    )
    for index, change in enumerate(changes):
        if len(target) >= MAX_DIFF_FILES:
            target[-1]["additional_omitted"] = (
                target[-1].get("additional_omitted", 0) + len(changes) - index
            )
            break
        record: dict[str, Any] = {"path": str(change["resolved_path"])}
        try:
            images = _images(change, min(remaining, MAX_DIFF_BYTES))
            if images is None:
                record["omitted"] = True
            else:
                old, new = images
                record.update(
                    old_text=old.decode()
                    if change["snapshot"].data is not None
                    else None,
                    new_text=new.decode(),
                )
                remaining -= len(old) + len(new)
        except UnicodeError:
            record["omitted"] = True
        target.append(record)
