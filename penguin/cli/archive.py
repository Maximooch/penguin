"""Operator-only maintenance for the optional local conversation search index."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]


def main(argv: Sequence[str]) -> int:
    """Refresh or clear the derived index without starting a client or model."""
    parser = argparse.ArgumentParser(
        prog="penguin archive",
        description="Manage a private, derived conversation search index.",
    )
    parser.add_argument("operation", choices=("refresh", "clear"))
    parser.add_argument("--workspace", type=Path, help="Penguin data workspace")
    parser.add_argument("--json", action="store_true", help="Print a JSON result")
    try:
        options = parser.parse_args(list(argv))
    except SystemExit as exit_status:
        return int(exit_status.code or 0)
    try:
        with redirect_stdout(sys.stderr):
            from penguin.tools.core.conversation_archive import (
                clear_index,
                refresh_index,
            )

            workspace = options.workspace or os.environ.get("PENGUIN_WORKSPACE")
            if not workspace:
                from penguin.config import get_workspace_root

                workspace = get_workspace_root()
            if options.operation == "refresh":
                counts = refresh_index(workspace)
                result = {"operation": "refresh", **counts}
                message = (
                    f"Indexed {counts['messages']} messages from {counts['sessions']} "
                    f"sessions. Skipped {counts['skipped']} files."
                )
            else:
                removed = clear_index(workspace)
                result = {"operation": "clear", "removed": removed}
                message = (
                    "Removed the archive index."
                    if removed
                    else "No archive index exists."
                )
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        print(
            "Could not update the archive index. Check the workspace and private "
            "cache permissions. Refresh requires SQLite FTS5 trigram and in-memory "
            "snapshot support. Direct JSON search remains available.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result) if options.json else message)
    return 0
