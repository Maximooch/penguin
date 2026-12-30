"""Local inspection of operator-managed notes, without starting a provider."""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]


def _workspace(selected: Path | None) -> Path:
    from penguin.security.approval_owner import approval_owner
    from penguin.system.execution_context import get_current_execution_context

    if approval_owner() is not None or get_current_execution_context() is not None:
        raise PermissionError("Memory inspection requires a local operator")
    source = selected or os.environ.get("PENGUIN_WORKSPACE")
    if not source:
        from penguin.config import get_workspace_root

        source = get_workspace_root()
    return Path(source).expanduser().absolute()


def _notes(options: argparse.Namespace) -> tuple[dict[str, Any], str]:
    from penguin.memory.local_notes import workspace_notes

    rows = []
    lines = []
    for entry in workspace_notes(_workspace(options.workspace)):
        row: dict[str, Any] = {
            "id": entry.id,
            "kind": entry.kind,
            "characters": len(entry.content),
        }
        line = f"{entry.id}  {entry.kind}  {len(entry.content)} characters"
        if options.show:
            row.update(category=entry.category, content=entry.content)
            # A hand-edited note must not execute terminal escape sequences.
            line += f"  {json.dumps(entry.category)}  {json.dumps(entry.content)}"
        lines.append(line)
        rows.append(row)
    return {"notes": rows}, "\n".join(lines) or "No local notes."


def main(argv: Sequence[str]) -> int:
    """Inspect stable content IDs for explicit recall in the user's config."""
    parser = argparse.ArgumentParser(prog="penguin memory")
    commands = parser.add_subparsers(dest="command", required=True)
    notes = commands.add_parser("notes", help="List local note IDs")
    notes.add_argument("--workspace", type=Path, help="Penguin data workspace")
    notes.add_argument("--json", action="store_true", help="Emit JSON")
    notes.add_argument(
        "--show", action="store_true", help="Include private note content and category"
    )
    try:
        options = parser.parse_args(list(argv))
    except SystemExit as status:
        return int(status.code or 0)
    try:
        with redirect_stdout(sys.stderr):
            result, readable = _notes(options)
    except (OSError, ValueError, RuntimeError):
        print(
            "Unable to read local notes. Check the workspace, file permissions "
            "and YAML syntax.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result) if options.json else readable)
    return 0
