"""Short-lived authority for local, explicitly interactive MCP clients."""

from __future__ import annotations

import threading
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.tools.providers.mcp import MCPToolProvider

__all__ = ["delegated_mcp_scope", "mcp_operator_scope", "operator_access"]


class _Access:
    """Retire inherited references and close every transport at scope exit."""

    def __init__(self) -> None:
        self.active = True
        self._lock = threading.RLock()
        self._providers: dict[MCPToolProvider, MCPToolProvider] = {}

    def provider(self, default: MCPToolProvider) -> MCPToolProvider:
        from penguin.tools.providers.mcp import MCPToolProvider

        with self._lock:
            if not self.active:
                return default
            if default not in self._providers:
                self._providers[default] = MCPToolProvider(default, operator=self)
            return self._providers[default]

    def close(self) -> None:
        with self._lock:
            self.active = False
            providers = list(self._providers.values())
            self._providers.clear()
        with ExitStack() as stack:
            for provider in providers:
                stack.callback(provider.close)


_OPERATOR: ContextVar[_Access | None] = ContextVar("mcp_operator", default=None)


def operator_access() -> _Access | None:
    """Exclude managed children and non-default agent identities."""
    access = _OPERATOR.get()
    if access is None or not access.active:
        return None
    from penguin.multi.executor import current_agent_task
    from penguin.security.approval_owner import approval_owner
    from penguin.system.execution_context import get_current_execution_context

    context = get_current_execution_context()
    if (
        approval_owner() is not None
        or current_agent_task() is not None
        or (context is not None and context.agent_id not in {None, "default"})
    ):
        return None
    return access


@contextmanager
def mcp_operator_scope() -> Iterator[None]:
    """Enable the local desktop grant for one trusted headless operation."""
    access = _Access()
    token = _OPERATOR.set(access)
    try:
        yield
    finally:
        _OPERATOR.reset(token)
        access.close()


@contextmanager
def delegated_mcp_scope() -> Iterator[None]:
    """Do not propagate local operator authority into a delegated transport."""
    token = _OPERATOR.set(None)
    try:
        yield
    finally:
        _OPERATOR.reset(token)
