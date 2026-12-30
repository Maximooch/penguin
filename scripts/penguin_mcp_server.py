#!/usr/bin/env -S uv run
"""Compatibility entry point for the installed Penguin MCP server."""

from penguin.integrations.mcp.serve import main, parse_args

__all__ = ["main", "parse_args"]


if __name__ == "__main__":
    main()
