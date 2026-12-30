"""Bind operator workspace notes to a single authorized Engine turn."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from penguin.security.approval_owner import approval_owner

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from .recall import Recall

__all__ = [
    "active_recall",
    "add_workspace_context",
    "without_workspace_notes",
    "workspace_session",
    "workspace_turn",
]

logger = logging.getLogger(__name__)
_P = ParamSpec("_P")
_T = TypeVar("_T")
_Model = tuple[str, str, str | None]


@dataclass(repr=False)
class _Binding:
    """Tasks inheriting a context cannot keep using it after the turn exits."""

    client: Any
    model: _Model
    request_id: str | None
    session_id: str
    agent_id: str
    notes: str
    recall: Recall | None
    principal: str | None
    workspace: str | None
    active: bool = True


_enabled: ContextVar[bool] = ContextVar("local_workspace_session", default=False)
_current: ContextVar[_Binding | None] = ContextVar("workspace_prompt", default=None)


@contextmanager
def workspace_session(*, enabled: bool = True) -> Iterator[None]:
    """Explicitly allow an interactive turn to look up user-side preferences."""
    token = _enabled.set(enabled)
    try:
        yield
    finally:
        _enabled.reset(token)


@contextmanager
def without_workspace_notes() -> Iterator[None]:
    """Detach unattended work from interactive notes and admission markers."""
    token = _current.set(None)
    try:
        with workspace_session(enabled=False):
            yield
    finally:
        _current.reset(token)


def _model_config(config: Any) -> _Model | None:
    provider = getattr(config, "provider", None)
    model = getattr(config, "model", None)
    endpoint = getattr(config, "api_base", None)
    if (
        not isinstance(provider, str)
        or not isinstance(model, str)
        or not model
        or not provider
        or (endpoint is not None and not isinstance(endpoint, str))
    ):
        return None
    return provider, model, endpoint


def _model(client: Any) -> _Model | None:
    return _model_config(getattr(client, "model_config", None))


def _matches(scope: Any, session_id: str, agent_id: str) -> bool:
    return (
        getattr(scope, "session_id", None) in (None, session_id)
        and getattr(scope, "conversation_id", None) in (None, session_id)
        and getattr(scope, "agent_id", None) in (None, agent_id)
        and getattr(scope, "approval_policy", None) is None
        and getattr(scope, "allowed_roots", None) is None
        and getattr(scope, "tool_call_id", None) is None
    )


async def _binding(owner: Any, arguments: dict[str, Any]) -> _Binding | None:
    import yaml

    from penguin.memory.access import private_agent

    from .recall import memory_enabled
    from .workspace_files import read_workspace_input

    client = arguments.get("api_client_override") or getattr(owner, "api_client", None)
    target = _model(client)
    workspace = getattr(getattr(owner, "project_manager", None), "workspace_path", None)
    if not target or not isinstance(workspace, (str, Path)):
        return None
    requested = arguments.get("model_config_override")
    if requested is not None and _model_config(requested) != target:
        return None
    manager = arguments.get("conversation_manager")
    scope = arguments.get("execution_context")
    session = getattr(getattr(manager, "conversation", None), "session", None)
    session_id = getattr(session, "id", None)
    agent_id = (
        arguments.get("agent_id") or getattr(scope, "agent_id", None) or "default"
    )
    if (
        not isinstance(session_id, str)
        or arguments.get("scoped_conversation_id") not in (None, session_id)
        or arguments.get("request_session_id") not in (None, session_id)
        or not _matches(scope, session_id, agent_id)
        or private_agent(owner, agent_id, session_id)
    ):
        return None
    metadata = getattr(session, "metadata", {})
    main = (
        isinstance(metadata, dict)
        and not any(
            metadata.get(key)
            for key in (
                "parent_id",
                "parent_session_id",
                "parent_agent_id",
                "channel",
                "link",
                "is_sub_agent",
                "is_subagent",
            )
        )
        and not (arguments.get("context") or {}).get("task_mode")
        and not getattr(scope, "permission_mode", None)
        and target == _model(getattr(owner, "api_client", None))
    )
    project = getattr(scope, "project_root", None) or getattr(scope, "directory", None)
    active_root = getattr(scope, "workspace_root", None)
    tools = getattr(owner, "tool_manager", None)
    tool_workspace = getattr(tools, "workspace_root", None)
    try:
        if active_root and Path(active_root).resolve() != Path(workspace).resolve():
            return None
        inputs = await asyncio.to_thread(
            read_workspace_input,
            Path(workspace),
            target,
            agent_id,
            session_id,
            main=main,
            project=Path(project) if project else None,
            allow_recall=(
                memory_enabled(getattr(owner, "config", None))
                and memory_enabled(getattr(tools, "config", None))
                and (
                    not tool_workspace
                    or Path(tool_workspace).resolve() == Path(workspace).resolve()
                )
            ),
        )
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        # Parsing errors can include source lines containing private settings.
        logger.warning("Ignoring unreadable or unsafe workspace bootstrap input")
        return None
    if not inputs:
        return None
    return _Binding(
        client,
        target,
        getattr(scope, "request_id", None),
        session_id,
        agent_id,
        inputs.instructions,
        inputs.recall,
        approval_owner(),
        active_root,
    )


def workspace_turn(
    operation: Callable[_P, Awaitable[_T]],
) -> Callable[_P, Awaitable[_T]]:
    """Load once after transcript resolution and mask inherited parent notes."""

    @wraps(operation)
    async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        binding = None
        if _enabled.get():
            owner = args[0] if args else kwargs.get("owner")
            binding = await _binding(owner, kwargs)
        token = _current.set(binding)
        try:
            with workspace_session(enabled=False):
                return await operation(*args, **kwargs)
        finally:
            if binding is not None:
                binding.active = False
            _current.reset(token)

    return wrapped


def _active_binding(client: Any) -> _Binding | None:
    binding = _current.get()
    if (
        binding is None
        or not binding.active
        or binding.client is not client
        or binding.model != _model(client)
        or binding.principal != approval_owner()
    ):
        return None
    from penguin.system.execution_context import get_current_execution_context

    scope = get_current_execution_context()
    if (
        getattr(scope, "request_id", None) != binding.request_id
        or getattr(scope, "workspace_root", None) != binding.workspace
        or not _matches(scope, binding.session_id, binding.agent_id)
    ):
        return None
    return binding


def active_recall(client: Any, session_id: str, agent_id: str) -> Recall | None:
    """Return memory only for the live, explicitly selected context packet."""
    binding = _active_binding(client)
    if (
        binding is None
        or binding.session_id != session_id
        or binding.agent_id != agent_id
    ):
        return None
    return binding.recall


def add_workspace_context(
    client: Any, messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Build an ephemeral request packet without editing shared prompts or history."""
    binding = _active_binding(client)
    if binding is None or not binding.notes:
        return messages
    from .request import request_system_prompt

    base = request_system_prompt(client)
    if (
        messages
        and isinstance(base, str)
        and messages[0].get("role") == "system"
        and messages[0].get("content") == base
    ):
        return [
            {**messages[0], "content": base + "\n\n" + binding.notes},
            *messages[1:],
        ]
    return [{"role": "system", "content": binding.notes}, *messages]
