#!/usr/bin/env -S uv run
"""Compatibility entrypoint using the same startup and auth checks as penguin-web."""

from penguin.web.server import main

__all__ = ["main"]


if __name__ == "__main__":
    raise SystemExit(main())
