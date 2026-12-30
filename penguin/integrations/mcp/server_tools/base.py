"""Shared MCP server-tool descriptors."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable


@dataclass
class MCPServerTool:
    """A Penguin runtime capability exposed as an MCP server tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    native_handler: Callable[..., Any] | None = None
    argument_types: dict[str, Any] = field(default_factory=dict)


__all__ = ["MCPServerTool"]
