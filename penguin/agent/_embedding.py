"""Own one event loop per blocking agent and release only owned resources."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from typing import TYPE_CHECKING, ParamSpec, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


_P = ParamSpec("_P")
_R = TypeVar("_R")


class BlockingRunner:
    """A blocking agent is restricted to its creating thread, outside async code."""

    def __init__(self) -> None:
        self._thread = threading.current_thread()
        self._closed = False
        self._check_owner()
        self._runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)

    def _check_owner(self) -> None:
        if self._closed:
            raise RuntimeError("PenguinAgent is closed")
        if self._thread is not threading.current_thread():
            raise RuntimeError("Use PenguinAgent on its creating thread")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        raise RuntimeError("Use PenguinAgentAsync inside an active event loop")

    def call(
        self,
        operation: Callable[_P, Awaitable[_R]],
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _R:
        """Capture caller context for each operation, including tool permissions."""
        return self.in_context(contextvars.copy_context(), operation, *args, **kwargs)

    def in_context(
        self,
        context: contextvars.Context,
        operation: Callable[_P, Awaitable[_R]],
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _R:
        """Keep one context across all iterations and finalization of a stream."""
        self._check_owner()

        async def invoke() -> _R:
            return await operation(*args, **kwargs)

        return self._runner.run(invoke(), context=context)

    def close(self, release: Callable[[], Awaitable[None]] | None = None) -> None:
        """Close the loop once, even if the agent reports a cleanup failure."""
        if self._closed:
            return
        self._check_owner()
        try:
            if release is not None:
                self.call(release)
        finally:
            self._closed = True
            self._runner.close()
