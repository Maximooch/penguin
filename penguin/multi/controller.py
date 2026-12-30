"""Own child execution within one core and one root session."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.multi.control_monitor import AgentControlMonitor
from penguin.multi.executor import AgentExecutor
from penguin.multi.scheduler import ChildScheduler
from penguin.multi.store import store_for
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.multi.records import AgentRuntimeSpec

__all__ = [
    "AgentTreeController",
    "active_agent_tree",
    "agent_tree_for",
    "agent_trees_for",
    "check_single_turn_owner",
    "pending_agents",
    "shutdown_agent_trees",
]

_ACTIVE_TREE: ContextVar[AgentTreeController | None] = ContextVar(
    "penguin_agent_tree", default=None
)


class AgentTreeController:
    """A root's children share this controller even in separate conversations."""

    def __init__(
        self,
        core: Any,
        root_session_id: str | None,
        *,
        scheduler: ChildScheduler | None = None,
    ) -> None:
        self.core = core
        self.root_session_id = root_session_id
        self.root_id = root_session_id or f"runtime-{uuid4().hex}"
        self.store = store_for(core)
        self.worktree_lock = asyncio.Lock()
        self.runtimes: dict[str, AgentRuntimeSpec] = {}
        self.retiring: set[str] = set()
        self._requests: dict[tuple[str, str], AgentRuntimeSpec] = {}
        self.executor = AgentExecutor(core, scheduler=scheduler)
        self.executor.owner = self
        self._shutdown: asyncio.Task[int] | None = None
        self.control_monitor = AgentControlMonitor(self)

    @contextmanager
    def reserve(
        self,
        agent_id: str,
        parent_execution_id: str,
        request_id: str | None,
        request_digest: str,
    ) -> Iterator[AgentRuntimeSpec | None]:
        """Serialize synchronous graph changes and reserve the local storage path.

        The reservation must never span an await. Descendants can use duplicate
        display names, but two live agent IDs cannot own the same session folder.
        """
        registry = _registry(self.core, create=True)
        if registry is None:
            raise RuntimeError("Agent admission requires a core")
        with registry.lock:
            if registry.closing or self._shutdown is not None:
                raise RuntimeError("Agent trees are shutting down")
            if request_id:
                previous = self._requests.get((parent_execution_id, request_id))
                if previous is not None:
                    if previous.request_digest != request_digest:
                        raise ValueError("Conflicting reuse of a spawn request ID")
                    yield previous
                    return
            if agent_id in registry.pending or any(
                agent_id in other.runtimes for other in registry.by_root.values()
            ):
                raise ValueError(f"Agent '{agent_id}' already exists")
            registry.pending.add(agent_id)
            try:
                yield None
            finally:
                registry.pending.remove(agent_id)

    def publish(self, spec: AgentRuntimeSpec) -> None:
        """Install an admitted runtime and its immutable replay identity."""
        if self.store is not None:
            self.store.add(spec)
        self.attach_runtime(spec)

    def attach_runtime(self, spec: AgentRuntimeSpec) -> None:
        """Install a committed runtime and the original parent-scoped replay key."""
        self.runtimes[spec.agent_id] = spec
        if spec.request_id:
            self._requests[(spec.parent_execution_id, spec.request_id)] = spec
        self.control_monitor.arm()

    def forget(self, spec: AgentRuntimeSpec) -> None:
        """Dispose only the runtime this caller owns."""
        if self.runtimes.get(spec.agent_id) is not spec:
            return
        if self.store is not None:
            self.store.remove(spec.runtime_id)
        self.detach(spec)

    def detach(self, spec: AgentRuntimeSpec) -> None:
        """Release an in-memory handle only for the named runtime generation."""
        if self.runtimes.get(spec.agent_id) is not spec:
            return
        # Shutdown leaves terminal status readable to observers of this core.
        if self._shutdown is None:
            self.executor.detach(spec.agent_id)
        self.runtimes.pop(spec.agent_id)
        if spec.request_id:
            self._requests.pop((spec.parent_execution_id, spec.request_id), None)

    @contextmanager
    def activate(self) -> Iterator[AgentTreeController]:
        """Propagate ownership independently of the child's execution context."""
        token = _ACTIVE_TREE.set(self)
        try:
            yield self
        finally:
            _ACTIVE_TREE.reset(token)

    @property
    def active(self) -> bool:
        """Whether detaching this controller would abandon work."""
        return bool(self.executor.pending_count or self.executor.running_count)

    def attach(self, executor: AgentExecutor) -> None:
        """Install a custom executor before work starts on this root."""
        if executor is self.executor:
            return
        if executor._core is not self.core or executor.owner not in (None, self):
            raise ValueError("The executor belongs to a different agent tree")
        if self.active or self._shutdown is not None:
            raise RuntimeError("Cannot replace an active or closing agent executor")
        self.executor = executor
        executor.owner = self

    async def _dispose(self) -> int:
        from penguin.multi.disposal import dispose_tree

        await self.control_monitor.close()
        return await dispose_tree(self)

    async def shutdown(self) -> int:
        """Join the same disposal operation even if a waiter is cancelled."""
        if self._shutdown is None:
            self._shutdown = asyncio.create_task(self._dispose())
        return await asyncio.shield(self._shutdown)


class _AgentTrees:
    """Owned by the core. No process-wide map holds cores or their event loops."""

    def __init__(self) -> None:
        self.lock = RLock()
        self.by_root: dict[str | None, AgentTreeController] = {}
        self.pending: set[str] = set()
        self.scheduler = ChildScheduler()
        self.closing = False


def _registry(core: Any, *, create: bool) -> _AgentTrees | None:
    if core is None:
        return None
    attributes = vars(core)
    registry = attributes.get("_agent_trees")
    if registry is None and create:
        registry = attributes.setdefault("_agent_trees", _AgentTrees())
    return registry


def active_agent_tree() -> AgentTreeController | None:
    """Read the current child execution's owner without recovering another tree."""
    return _ACTIVE_TREE.get()


def agent_tree_for(
    core: Any,
    *,
    create: bool = True,
    root_session_id: str | None = None,
    recover: bool = False,
) -> AgentTreeController | None:
    """Resolve by inherited ownership, then by the explicit request session.

    Never infer a root from the conversation manager's mutable current session.
    Unscoped Python calls have their own runtime-local root.
    """
    if root_session_id is None:
        active = _ACTIVE_TREE.get()
        if active is not None and active.core is core:
            return active
        context = get_current_execution_context()
        if context is not None:
            root_session_id = context.session_id or context.conversation_id or None
    if not create and recover and root_session_id:
        existing = agent_tree_for(core, create=False, root_session_id=root_session_id)
        if existing is not None:
            return existing
        store = store_for(core)
        create = bool(store and store.runtimes(root_session_id))
    registry = _registry(core, create=create)
    if registry is None:
        return None
    with registry.lock:
        tree = registry.by_root.get(root_session_id)
        if create and registry.closing:
            raise RuntimeError("Agent trees are shutting down")
        if tree is None and create:
            tree = AgentTreeController(
                core, root_session_id, scheduler=registry.scheduler
            )
            registry.by_root[root_session_id] = tree
            try:
                from penguin.multi.recovery import restore_agent_tree

                restore_agent_tree(tree)
            except BaseException:
                registry.by_root.pop(root_session_id, None)
                raise
        return tree


def agent_trees_for(core: Any) -> tuple[AgentTreeController, ...]:
    """Snapshot all roots for runtime shutdown and administrative use only."""
    registry = _registry(core, create=False)
    if registry is None:
        return ()
    with registry.lock:
        return tuple(registry.by_root.values())


def check_single_turn_owner(
    core: Any, agent_id: str | None, session_id: str | None
) -> None:
    """Allow only the admitted executor task to use its private conversation."""
    if not getattr(core, "__dict__", {}).get("_agent_trees"):
        return
    for tree in agent_trees_for(core):
        for spec in tuple(tree.runtimes.values()):
            if not spec.single_turn or (
                spec.agent_id != agent_id and spec.session_id != session_id
            ):
                continue
            current = tree.executor.latest(spec.agent_id)
            if (
                not current
                or current.task is not asyncio.current_task()
                or current.task_id != spec.initial_task_id
                or current.runtime_id != spec.runtime_id
                or agent_id != spec.agent_id
                or session_id != spec.session_id
            ):
                raise ValueError("Only the assigned single-turn task may execute")


def pending_agents(core: Any) -> frozenset[str]:
    """Suppress in-progress admissions from public roster and lookup APIs."""
    registry = _registry(core, create=False)
    if registry is None:
        return frozenset()
    with registry.lock:
        return frozenset(registry.pending)


async def shutdown_agent_trees(core: Any) -> int:
    """Stop admission before taking a stable snapshot of all owned roots."""
    registry = _registry(core, create=True)
    if registry is None:
        return 0
    with registry.lock:
        registry.closing = True
        trees = tuple(registry.by_root.values())
    return sum(await asyncio.gather(*(tree.shutdown() for tree in trees)))
