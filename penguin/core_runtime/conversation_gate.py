"""Serialize each resolved conversation and lend it only to awaited children."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

__all__ = [
    "SessionRequestGate",
    "child_turn_admission",
    "conversation_turn",
    "lend_to_children",
    "resolved_turn",
]


class SessionRequestGate(asyncio.Lock):
    """Recognize the actual HTTP task holder, never an inherited request ID."""

    def __init__(self) -> None:
        super().__init__()
        self.holder: asyncio.Task[Any] | None = None
        self.turn: _Turn | None = None
        self.claiming = 0
        self.changed = asyncio.Event()

    def signal(self) -> None:
        """Wake current waiters without admitting a later waiter accidentally."""
        previous, self.changed = self.changed, asyncio.Event()
        previous.set()

    async def acquire(self) -> bool:
        self.claiming += 1
        try:
            await super().acquire()
            self.holder = asyncio.current_task()
            return True
        finally:
            self.claiming -= 1
            self.signal()

    def release(self) -> None:
        self.holder = None
        super().release()
        self.signal()


@dataclass
class _Turn:
    """One writer. The outer gate remains locked throughout a nested handoff."""

    gate: SessionRequestGate
    writer: asyncio.Task[Any] | None
    permitted: Counter[asyncio.Task[Any]] = field(default_factory=Counter)
    borrower: asyncio.Task[Any] | None = None


_ACTIVE: ContextVar[_Turn | None] = ContextVar("conversation_writer", default=None)


@contextmanager
def _request_scope(owner: Any, conversation_id: str | None) -> Iterator[None]:
    """Give direct Engine calls an independent preload key, preserving permissions."""
    context = get_current_execution_context()
    if (context and context.request_id) or not callable(
        getattr(
            type(getattr(owner, "engine", None)),
            "prime_scoped_conversation_manager",
            None,
        )
    ):
        yield
        return
    scope = context or ExecutionContext(session_id=conversation_id)
    with execution_context_scope(replace(scope, request_id=uuid4().hex)):
        yield


@asynccontextmanager
async def resolved_turn(
    owner: Any,
    agent_id: str | None,
    conversation_id: str | None,
    resolve: Callable[..., Any],
    *,
    log: Any,
) -> AsyncIterator[Any]:
    """Protect the selected transcript even under a different transport ID."""
    from penguin.core_runtime.process_lifecycle import get_session_request_gate
    from penguin.multi.controller import check_single_turn_owner

    check_single_turn_owner(owner, agent_id, conversation_id)
    with _request_scope(owner, conversation_id):
        base = getattr(owner, "conversation_manager", None)
        mutable = not getattr(owner, "engine", None) and callable(
            getattr(base, "set_current_agent", None)
        )
        if mutable:
            # The legacy manager switches global pointers. Do not activate it
            # while a previous call is still using those same pointers.
            manager = base
            if agent_id and callable(getattr(base, "get_agent_conversation", None)):
                selected = base.get_agent_conversation(agent_id)
            else:
                selected = base.conversation
        else:
            manager = resolve(owner, agent_id, log=log)
            selected = getattr(manager, "conversation", None)
        session = getattr(selected, "session", None)
        target = conversation_id or getattr(session, "id", None)
        gate = get_session_request_gate(owner, target)
        async with conversation_turn(gate):
            if not mutable:
                yield manager
                return
            if not hasattr(owner, "_legacy_manager_lock"):
                owner._legacy_manager_lock = asyncio.Lock()
            async with owner._legacy_manager_lock:
                manager = resolve(owner, agent_id, log=log)
                if not conversation_id and selected is not manager.conversation:
                    raise RuntimeError("Conversation changed while waiting for access")
                yield manager


@asynccontextmanager
async def conversation_turn(gate: asyncio.Lock) -> AsyncIterator[None]:
    """Hold a resolved transcript from before loading through final persistence."""
    if not isinstance(gate, SessionRequestGate):
        async with gate:
            yield
        return
    task = asyncio.current_task()
    if gate.turn and gate.turn.writer is task:
        raise RuntimeError("A conversation turn cannot recursively call itself")
    borrowed = gate.turn and gate.turn.borrower is task
    reserved = gate.turn is None and gate.holder is task
    async with nullcontext() if borrowed or reserved else gate:
        turn = _Turn(gate, task)
        previous, gate.turn = gate.turn, turn
        gate.signal()
        token = _ACTIVE.set(turn)
        try:
            yield
        finally:
            turn.writer = None
            gate.turn = previous
            gate.signal()
            _ACTIVE.reset(token)


@asynccontextmanager
async def child_turn_admission(owner: Any, spec: Any) -> AsyncIterator[None]:
    """Park a shared child before consuming scheduler capacity or its time budget."""
    if not spec or not spec.options.get("share_session"):
        yield
        return
    from penguin.core_runtime.process_lifecycle import get_session_request_gate

    gate = get_session_request_gate(owner, spec.session_id)
    if not isinstance(gate, SessionRequestGate):
        yield
        return
    task = asyncio.current_task()
    if task is None or task is gate.holder:
        raise RuntimeError("Child admission requires a separate task")
    # A later request may already be ahead of a background child in the
    # session queue. Consult the current owner, not a stale inherited scope.
    while gate.locked() or gate.claiming:
        parent = gate.turn
        if parent and parent.permitted[task] and parent.borrower is None:
            parent.borrower = task
            try:
                yield
            finally:
                parent.borrower = None
                gate.signal()
            return
        await gate.changed.wait()
    async with gate:
        yield


@asynccontextmanager
async def lend_to_children(
    tasks: set[asyncio.Task[Any]], *, bounded: bool
) -> AsyncIterator[None]:
    """Yield only to named descendants during an unbounded parent observation.

    A bounded observer must be able to resume writing at its deadline. It cannot
    lend the same transcript to a provider turn of indeterminate duration.
    """
    turn = _ACTIVE.get()
    if not turn or not turn.writer or bounded:
        yield
        return
    turn.permitted.update(tasks)
    turn.gate.signal()
    try:
        yield
    finally:
        for child in tasks:
            turn.permitted[child] -= 1
            if not turn.permitted[child]:
                del turn.permitted[child]
        borrower = turn.borrower
        if borrower is not None and borrower in tasks:
            observer = asyncio.current_task()
            if observer and observer.cancelling():
                borrower.cancel()
            # A wait-for-any may have observed an isolated sibling. The shared
            # writer must relinquish the transcript before the parent can resume.
            await asyncio.wait([borrower])
