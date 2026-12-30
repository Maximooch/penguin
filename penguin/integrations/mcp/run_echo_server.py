"""Run a local HTTP echo demo using the installed Penguin package."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from penguin.integrations.mcp.echo import start_server

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> None:
    """Parse the echo server's listening address."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    start_server(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
