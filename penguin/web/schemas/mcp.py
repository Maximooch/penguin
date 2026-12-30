"""Allowlisted MCP diagnostics. Transport parameters and content are private."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

__all__ = ["MCPHostStatus"]


class CatalogStatus(BaseModel):
    """A missing count means no current listing has been obtained."""

    revision: int
    count: int | None


class ServerStatus(BaseModel):
    """Connection metadata without command, URL, environment or headers."""

    status: Literal["connected", "connecting", "disconnected", "failed"]
    transport: Literal["stdio", "sse", "streamable_http"]
    default_tools_approval_mode: Literal["auto", "prompt", "writes", "approve", "deny"]
    tool_count: int
    tools: list[str]
    error: str | None
    list_changed: bool
    last_changed_at: float | None
    failure_count: int
    retry_in_seconds: float | None
    output_token_limit: int | None
    catalogs: dict[str, CatalogStatus]


class MCPHostStatus(BaseModel):
    """Provider state visible to the authenticated operator."""

    enabled: bool
    initialized: bool
    available: bool = False
    discovered: bool = False
    closed: bool = False
    server_count: int = 0
    tool_count: int = 0
    servers: dict[str, ServerStatus] = Field(default_factory=dict)
