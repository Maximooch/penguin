"""Disabled contributor API retained for older Penguin integrations.

Project references use ContextWindowManager and ProjectReferences. These
compatibility calls have no filesystem, retrieval or model side effects.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = [
    "CONTEXT_CONTRIBUTORS_ENABLED",
    "assemble_smart_context",
    "get_contributor_manager",
]

CONTEXT_CONTRIBUTORS_ENABLED: Final = False


def assemble_smart_context(*_args: Any, **_kwargs: Any) -> tuple[str, dict[str, str]]:
    """Return the documented disabled result without examining caller input."""
    return "", {"error": "Context contributors system disabled", "status": "disabled"}


class _DisabledManager:
    assemble_context_content = staticmethod(assemble_smart_context)


def get_contributor_manager(*_args: Any, **_kwargs: Any) -> _DisabledManager:
    """Return a stateless facade for legacy callers."""
    return _DisabledManager()
