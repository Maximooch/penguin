"""Worktree ownership and trusted turn scope for managed child runtimes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.environments import (
    EnvironmentFailure,
    EnvironmentManager,
    ExecutionEnvironment,
    active_environment,
)
from penguin.environments.manager import workspace_for
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from penguin.multi.records import AgentRuntimeSpec

__all__ = [
    "WorktreeProvision",
    "bind_checkout",
    "check_active_checkout",
    "child_checkout",
    "close_checkout",
    "environment_view",
    "requires_worktree",
    "validate_checkout",
    "validate_session",
]

logger = logging.getLogger(__name__)
_SESSION_KEY = "_penguin_execution_environment_v1"


def requires_worktree(isolation: str, parent: AgentRuntimeSpec | None) -> bool:
    """An isolated parent cannot be downgraded by a delegated request."""
    current = active_environment()
    return (
        isolation == "worktree"
        or bool(current and current.provider == "worktree")
        or bool(parent and parent.environment_id)
    )


def _binding(root: str, runtime: str, agent: str, parent: str, digest: str) -> str:
    return hashlib.sha256(
        json.dumps(
            [root, runtime, agent, parent, digest], separators=(",", ":")
        ).encode()
    ).hexdigest()


def _spec_binding(spec: AgentRuntimeSpec) -> str:
    return _binding(
        spec.root_session_id,
        spec.runtime_id,
        spec.agent_id,
        spec.parent_execution_id,
        spec.request_digest,
    )


@dataclass(frozen=True)
class WorktreeProvision:
    """Preflight and allocate a checkout outside the synchronous graph reservation."""

    manager: EnvironmentManager
    directory: Path
    binding: str

    @classmethod
    def plan(
        cls,
        core: Any,
        *,
        root: str,
        runtime: str,
        agent: str,
        parent_id: str,
        parent_spec: AgentRuntimeSpec | None,
        parent_execution: str,
        digest: str,
    ) -> WorktreeProvision:
        """Resolve the source from a trusted execution or the parent's saved session."""
        active = active_environment()
        context = get_current_execution_context()
        if context and (
            context.approval_policy is not None or context.permission_mode is not None
        ):
            raise ValueError("A one-turn grant cannot provision a child checkout")
        if (
            parent_spec
            and parent_spec.environment_id
            and (not active or active.environment_id != parent_spec.environment_id)
        ):
            raise ValueError("An isolated parent must spawn from its own checkout")
        if active:
            directory = active.directory
        elif context and context.directory:
            directory = context.directory
        else:
            resolve = getattr(type(core), "resolve_agent_execution_scope", None)
            scope = resolve(core, parent_id) if callable(resolve) else {}
            directory = scope.get("directory")
        if not isinstance(directory, str) or not Path(directory).is_absolute():
            raise ValueError("A worktree requires a saved parent working directory")
        return cls(
            EnvironmentManager(workspace_for(core)),
            Path(directory),
            _binding(root, runtime, agent, parent_execution, digest),
        )

    def create(self) -> ExecutionEnvironment:
        try:
            return self.manager.create(
                self.directory,
                provider="worktree",
                runtime_binding=self.binding,
            )
        except (EnvironmentFailure, OSError) as exc:
            raise ValueError("Cannot provision an isolated child checkout") from exc

    async def provision(self) -> ExecutionEnvironment:
        """A cancelled waiter cannot publish an unowned child or leave a live lease."""
        work = asyncio.create_task(asyncio.to_thread(self.create))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            checkout = await work
            self.retire(checkout)
            raise

    def retire(self, checkout: ExecutionEnvironment) -> None:
        """Retain failed admissions for review without deleting files."""
        try:
            self.manager.stop(checkout.environment_id)
        except (EnvironmentFailure, OSError):
            logger.warning(
                "Unable to retire uncommitted child checkout %s",
                checkout.environment_id,
            )


def _session(core: Any, spec: AgentRuntimeSpec) -> Any:
    conversations = getattr(
        getattr(core, "conversation_manager", None), "agent_sessions", {}
    )
    conversation = conversations.get(spec.agent_id)
    session = getattr(conversation, "session", None)
    if not session or not spec.session_id or session.id != spec.session_id:
        raise ValueError("Isolated child session no longer matches the runtime")
    return session


def bind_checkout(
    core: Any, spec: AgentRuntimeSpec, checkout: ExecutionEnvironment
) -> AgentRuntimeSpec:
    """Bind the private checkout to the exact child session before publication."""
    if (
        checkout.runtime_binding != _spec_binding(spec)
        or spec.session_id == spec.parent_session_id
    ):
        raise ValueError("Child checkout ownership mismatch")
    child = _session(core, spec)
    store = core.conversation_manager.agent_session_managers[spec.agent_id]
    child.metadata.update(
        {
            _SESSION_KEY: checkout.environment_id,
            "directory": checkout.directory,
            "execution_allowed_roots": [checkout.directory],
        }
    )
    store.mark_session_modified(child.id)
    if not store.save_session(child):
        raise ValueError("Could not persist the child checkout")
    return replace(
        spec, environment_id=checkout.environment_id, directory=checkout.directory
    )


def validate_session(core: Any, spec: AgentRuntimeSpec) -> None:
    """Reject missing or reassigned session scope before dispatch or reattachment."""
    if spec.environment_id is None:
        conversations = getattr(
            getattr(core, "conversation_manager", None), "agent_sessions", {}
        )
        session = getattr(conversations.get(spec.agent_id), "session", None)
        if _SESSION_KEY in getattr(session, "metadata", {}):
            raise ValueError("A saved checkout cannot be replaced by a local runtime")
        return
    session = _session(core, spec)
    if (
        session.metadata.get(_SESSION_KEY) != spec.environment_id
        or session.metadata.get("directory") != spec.directory
        or session.metadata.get("execution_allowed_roots") != [spec.directory]
    ):
        raise ValueError("The saved child execution scope has changed")


def validate_checkout(core: Any, spec: AgentRuntimeSpec) -> None:
    """Require the private registry, original Git links and owner at recovery."""
    if spec.environment_id is None:
        return
    manager = EnvironmentManager(workspace_for(core))
    try:
        manager.recover(spec.environment_id)
        record = manager.verify_ready(
            spec.environment_id,
            runtime_binding=_spec_binding(spec),
        )
    except (EnvironmentFailure, OSError) as exc:
        raise ValueError("The saved child checkout is unavailable") from exc
    if (
        record.provider != "worktree"
        or record.directory != spec.directory
        or spec.options["share_session"]
        or spec.options["share_context_window"]
    ):
        raise ValueError("Child checkout identity changed")


def _owned_environment(
    workspace: Path, spec: AgentRuntimeSpec
) -> tuple[EnvironmentManager, ExecutionEnvironment]:
    if not spec.environment_id:
        raise ValueError("Agent does not own an environment")
    manager = EnvironmentManager(workspace)
    checkout = manager.store.get(spec.environment_id)
    if (
        checkout.runtime_binding != _spec_binding(spec)
        or checkout.provider != "worktree"
        or checkout.directory != spec.directory
    ):
        raise ValueError("Child checkout identity changed")
    return manager, checkout


def environment_view(core: Any, spec: AgentRuntimeSpec) -> dict[str, Any]:
    """Only public environment fields may enter agent/task responses."""
    try:
        _, checkout = _owned_environment(workspace_for(core), spec)
    except (EnvironmentFailure, ValueError, OSError):
        return {"environment_id": spec.environment_id, "status": "stale"}
    return checkout.public_view()


def check_active_checkout(
    core: Any, agent: str, session_id: str | None, directory: str | None
) -> None:
    """A private child must run through the lease-owning executor."""
    conversations = getattr(
        getattr(core, "conversation_manager", None), "agent_sessions", None
    )
    if not isinstance(conversations, dict):
        return
    session = getattr(conversations.get(agent), "session", None)
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict) or _SESSION_KEY not in metadata:
        return
    current = active_environment()
    if (
        current is None
        or current.environment_id != metadata[_SESSION_KEY]
        or current.directory != directory
        or session.id != session_id
    ):
        raise ValueError("Managed worktree agents must run through their executor")


def close_checkout(workspace: Path, spec: AgentRuntimeSpec) -> None:
    """Deleting a child stops the environment and retains its changes for review."""
    try:
        manager, checkout = _owned_environment(workspace, spec)
        manager.stop(checkout.environment_id)
    except (EnvironmentFailure, OSError) as exc:
        raise ValueError("Could not retire the child checkout") from exc


@asynccontextmanager
async def child_checkout(
    core: Any, spec: AgentRuntimeSpec, task_id: str
) -> AsyncIterator[None]:
    """Run every attempt, including retries, in the original verified checkout."""
    validate_session(core, spec)
    manager, checkout = _owned_environment(workspace_for(core), spec)
    async with manager.async_execution(
        checkout.environment_id,
        task_id,
        runtime_binding=_spec_binding(spec),
    ):
        yield
