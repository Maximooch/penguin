"""Admit an Engine project turn on the same writer gate as interactive chat."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.conversation_gate import resolved_turn
from penguin.core_runtime.conversations import load_process_conversation
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

__all__ = ["ProjectTurnError", "in_project_scope", "project_scope", "project_turn"]


class ProjectTurnError(RuntimeError):
    """Project admission failed. Retrying with another task is unsafe."""


@dataclass(frozen=True)
class _Binding:
    scope: ExecutionContext
    verify: Callable[[ExecutionContext], None] | None


_SCOPE: ContextVar[_Binding | None] = ContextVar("project_scope", default=None)
_log = logging.getLogger(__name__)


def in_project_scope() -> bool:
    """Whether the caller uses the isolated Engine conversation for this run."""
    return _SCOPE.get() is not None


@contextmanager
def project_scope(
    scope: ExecutionContext, verify: Callable[[ExecutionContext], None] | None = None
) -> Iterator[None]:
    """Carry the caller's policy across task claims, including continuous runs."""
    token = _SCOPE.set(_Binding(scope, verify))
    try:
        with execution_context_scope(scope):
            yield
    finally:
        _SCOPE.reset(token)


def _resolve(core: Any, agent_id: str, **_: Any) -> Any:
    manager = core.engine.get_conversation_manager(agent_id)
    if manager is None or manager is getattr(core, "conversation_manager", None):
        raise RuntimeError("Project execution requires an isolated conversation")
    return manager


@asynccontextmanager
async def project_turn(core: Any, arguments: dict[str, Any]) -> AsyncIterator[None]:
    """Preload each selected task, never redirecting a vanished session."""
    binding = _SCOPE.get()
    if binding is None:
        yield
        return
    admitted = False
    try:
        async with _admit(core, arguments, binding):
            admitted = True
            yield
    except Exception as exc:
        if admitted:
            raise
        raise ProjectTurnError("Could not bind the project session") from exc


@asynccontextmanager
async def _admit(
    core: Any, arguments: dict[str, Any], binding: _Binding
) -> AsyncIterator[None]:
    scope = binding.scope
    engine = core.engine
    target = scope.conversation_id
    actor = scope.agent_id or engine.default_agent_id
    coordinator = getattr(engine, "coordinator", None)
    if coordinator and arguments.get("agent_role"):
        selected = coordinator.select_agent(arguments["agent_role"])
        if selected and selected != actor:
            if scope.agent_id or target:
                raise RuntimeError("Assigned agent does not own the project session")
            actor = selected
    if arguments.get("agent_id") not in (None, actor):
        raise RuntimeError("Project task requested a different agent")
    arguments["agent_id"] = actor
    async with resolved_turn(core, actor, target, _resolve, log=_log) as manager:
        # The transcript can be re-bound or its permissions changed while a
        # writer ahead of us holds the gate, or between two selected tasks.
        if binding.verify:
            await asyncio.to_thread(binding.verify, scope)
        if target:
            result = load_process_conversation(
                manager, target, log=_log, require_existing_session=True
            )
            if not result.ok or result.scoped_session_id != target:
                raise RuntimeError("The project session no longer exists")
        engine.prime_scoped_conversation_manager(actor, manager)
        try:
            yield
        finally:
            # Cancellation/failure before Engine adopts the view must not leak it.
            pending = getattr(engine, "_pending_scoped_conversation_managers", None)
            key = (scope.request_id, actor)
            if isinstance(pending, dict) and pending.get(key) is manager:
                pending.pop(key)
