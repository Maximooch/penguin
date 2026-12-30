"""Isolate compatibility getters by caller without retaining completed tasks.

An adapter and its HTTP client can serve many conversations. Results travel
through LLMCallResult. The legacy getters and eager tool hooks belong only to
the task that called the adapter, including in the presence of child tasks.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property, wraps
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypeVar
from weakref import WeakKeyDictionary

from .contracts import FinishReason, LLMCallResult, LLMError, LLMRequestLifecycle
from .tool_call_accumulator import ToolCallAccumulator

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

__all__ = ["RequestStateOwner", "scoped_request"]


@dataclass
class _RequestState:
    """Mutable fields of a single in-progress or recently completed call."""

    usage: dict[str, Any] = field(default_factory=dict)
    error: LLMError | None = None
    finish_reason: FinishReason = FinishReason.UNKNOWN
    reasoning: str = ""
    reasoning_debug: dict[str, Any] = field(default_factory=dict)
    provider_data: dict[str, Any] = field(default_factory=dict)
    lifecycle: LLMRequestLifecycle | None = None
    result: LLMCallResult | None = None
    tools: ToolCallAccumulator = field(default_factory=ToolCallAccumulator)
    tools_enabled: bool = False
    active: bool = False


_Owner = asyncio.Task[Any] | threading.Thread


def _caller() -> _Owner:
    """Use the synchronous thread only for callers outside an asyncio task."""
    try:
        task = asyncio.current_task()
    except RuntimeError:  # No running loop.
        task = None
    return task or threading.current_thread()


class RequestStateOwner:
    """Compatibility state for a client shared by concurrent callers.

    A ContextVar with a mutable default would let a newly spawned child drain
    its parent's tool queue. Keying by the actual task also protects calls to
    getters *before* the child starts its own request. Weak keys retire the
    compatibility view when its caller is collected.
    """

    @cached_property
    def _requests(self) -> WeakKeyDictionary[_Owner, _RequestState]:
        return WeakKeyDictionary()

    @property
    def _response(self) -> _RequestState:
        owner = _caller()
        state = self._requests.get(owner)
        if state is None:
            self._requests[owner] = state = _RequestState()
        return state

    @property
    def _tool_calls(self) -> ToolCallAccumulator:
        """Expose the current caller's accumulator to the eager read dispatcher."""
        return self._response.tools

    @contextmanager
    def independent_request(self) -> Iterator[None]:
        """Keep a nested call visible until its caller captures the result.

        A stream callback may use the same client to ask a second question on
        this task. Restore the outer adapter view only after the nested client
        has copied the nested adapter's result, including its pending calls.
        """
        owner = _caller()
        prior = self._requests.get(owner)
        if prior is None or not prior.active:
            yield
            return
        del self._requests[owner]
        try:
            yield
        finally:
            self._requests[owner] = prior

    def snapshot_tool_calls(self) -> list[dict[str, Any]]:
        """Return detached pending records without consuming executable calls."""
        return self._tool_calls.snapshot()


_P = ParamSpec("_P")
_R = TypeVar("_R")
_T = TypeVar("_T", bound=RequestStateOwner)


def scoped_request(
    method: Callable[Concatenate[_T, _P], Awaitable[_R]],
) -> Callable[Concatenate[_T, _P], Awaitable[_R]]:
    """Start fresh state per attempt and restore an enclosing callback's state."""

    @wraps(method)
    async def invoke(self: _T, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        owner = _caller()
        prior = self._requests.get(owner)
        current = _RequestState(active=True, tools_enabled=bool(kwargs.get("tools")))
        if prior is not None and not prior.active:
            # The engine registers a callback on this task's accumulator
            # before dispatch and detaches it after all attempts finish.
            current.tools = prior.tools
            current.tools.begin_attempt()
        self._requests[owner] = current
        try:
            result = await method(self, *args, **kwargs)
            if current.error is not None:
                current.tools.discard()
            return result
        except BaseException:
            current.tools.discard()
            raise
        finally:
            current.active = False
            if prior is not None and prior.active:
                self._requests[owner] = prior

    return invoke
