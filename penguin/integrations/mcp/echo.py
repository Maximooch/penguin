"""Inert MCP echo fixtures for local protocol checks."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

__all__ = [
    "create_echo_server",
    "echo_prompt",
    "echo_resource",
    "echo_tool",
    "start_server",
]


def echo_resource(message: str) -> str:
    """Echo a message as a resource."""
    return f"Resource echo: {message}"


def echo_tool(message: str) -> str:
    """Echo a message as a tool."""
    return f"Tool echo: {message}"


def echo_prompt(message: str) -> str:
    """Create an echo prompt."""
    return f"Please process this message: {message}"


def create_echo_server(host: str = "127.0.0.1", port: int = 8000) -> FastMCP:
    """Build an SDK server without starting a listener."""
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("Echo", host=host, port=port)
    server.resource("echo://{message}")(echo_resource)
    server.tool()(echo_tool)
    server.prompt()(echo_prompt)
    return server


def start_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Serve the demo at the selected HTTP address."""
    create_echo_server(host, port).run(transport="streamable-http")


if __name__ == "__main__":
    start_server()
