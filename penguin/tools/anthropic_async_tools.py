"""Anthropic Async Tools (``status: "running"`` + ``wait_20261101``) helpers.

Re-exports ``AsyncToolBridge`` as ``AnthropicAsyncToolBridge`` for backward
compatibility alongside Anthropic-specific model gating and ``wait_20261101``
schema builders.
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional

from penguin.tools.async_tool_bridge import AsyncProcessHandle, AsyncToolBridge

__all__ = [
    "ANTHROPIC_WAIT_TOOL_TYPE",
    "ANTHROPIC_WAIT_TOOL_NAME",
    "DEFAULT_MAX_WAIT_SECONDS",
    "MAX_WAIT_SECONDS_LIMIT",
    "supports_anthropic_async_tools",
    "build_anthropic_wait_tool",
    "AsyncProcessHandle",
    "AnthropicAsyncToolBridge",
]

ANTHROPIC_WAIT_TOOL_TYPE = "wait_20261101"
ANTHROPIC_WAIT_TOOL_NAME = "wait"
DEFAULT_MAX_WAIT_SECONDS = 600
MAX_WAIT_SECONDS_LIMIT = 86_400

_CLAUDE_VERSION_RE = re.compile(
    r"claude(?:-[a-z]+)?-(\d+)(?:[.-](\d+))?", re.IGNORECASE
)


def supports_anthropic_async_tools(
    model_name: Optional[str],
    *,
    env_override: Optional[bool] = None,
) -> bool:
    """Return whether Anthropic Async Tools should be enabled for ``model_name``.

    Supports Claude Opus 4.8+ and Claude 5+ by default, or an explicit override
    via ``env_override`` or ``PENGUIN_ANTHROPIC_ASYNC_TOOLS``.
    """
    if env_override is not None:
        return bool(env_override)

    raw_env = os.getenv("PENGUIN_ANTHROPIC_ASYNC_TOOLS", "").strip().lower()
    if raw_env in {"1", "true", "yes", "on"}:
        return True
    if raw_env in {"0", "false", "no", "off"}:
        return False

    name = str(model_name or "").strip().lower()
    if not name:
        return False
    match = _CLAUDE_VERSION_RE.search(name)
    if match is None:
        return False
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    if major >= 5:
        return True
    if major == 4 and minor >= 8:
        return True
    return False


def build_anthropic_wait_tool(
    max_wait_seconds: Optional[int] = None,
) -> dict[str, Any]:
    """Return the provider-defined ``wait_20261101`` tool schema for Messages API."""
    seconds = (
        DEFAULT_MAX_WAIT_SECONDS
        if max_wait_seconds is None
        else max(1, min(int(max_wait_seconds), MAX_WAIT_SECONDS_LIMIT))
    )
    return {
        "type": ANTHROPIC_WAIT_TOOL_TYPE,
        "name": ANTHROPIC_WAIT_TOOL_NAME,
        "max_wait_seconds": seconds,
    }


AnthropicAsyncToolBridge = AsyncToolBridge
