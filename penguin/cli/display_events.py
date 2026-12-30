"""Own CLI display subscriptions and marshal updates onto the chat loop."""

from __future__ import annotations

import asyncio
import logging
from contextlib import ExitStack, contextmanager
from threading import get_ident
from typing import TYPE_CHECKING, Any

from .events import EventType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = ["display_subscriptions"]

logger = logging.getLogger(__name__)


@contextmanager
def display_subscriptions(cli: Any) -> Iterator[None]:
    """Keep display mutations on the owner thread until this chat exits."""
    if cli.core is None:
        # A headless command loop can run without a core or event bus.
        yield
        return
    loop = asyncio.get_running_loop()
    owner = get_ident()
    active = True

    def bind(callback: Callable[..., None]) -> Callable[..., None]:
        def deliver(*args: Any) -> None:
            if active:
                try:
                    callback(*args)
                except Exception:
                    logger.exception("Display callback failed")

        def dispatch(*args: Any) -> None:
            if not active:
                return
            if get_ident() == owner:
                deliver(*args)
                return
            try:
                loop.call_soon_threadsafe(deliver, *args)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        return dispatch

    manager = cli.event_manager
    subscriptions = (
        (EventType.STREAM_CHUNK, manager.handle_stream_chunk_event),
        (EventType.MESSAGE, manager.handle_message_event),
        (EventType.STATUS, manager.handle_status_event),
        (EventType.TOOL, manager.handle_tool_event),
        (EventType.ERROR, manager.handle_error_event),
    )
    with ExitStack() as cleanup:
        try:
            for event, callback in subscriptions:
                handler = bind(callback)
                cli._event_bus.subscribe(event.value, handler)
                cleanup.callback(cli._event_bus.unsubscribe, event.value, handler)
            progress = bind(cli.on_progress_update)
            cli.core.register_progress_callback(progress)
            cleanup.callback(cli.core.unregister_progress_callback, progress)
            yield
        finally:
            # A thread may already have queued a callback when the chat exits.
            active = False
