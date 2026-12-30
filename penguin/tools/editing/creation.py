"""Create-only operations use the same publication and observation boundary."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .observation import record_edits
from .transaction import FileChange, FileSnapshot, StaleEditError, commit_changes

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["create_text_file"]


def create_text_file(resolve: Callable[[], Path], content: str) -> Path:
    """Create exactly the authorized target or fail without reading a competitor."""
    if not isinstance(content, str):
        raise TypeError("New file content must be text")
    path = resolve()
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError("File already exists. Use write_file to replace it.")

    def validate(selected: Path) -> None:
        if resolve() != selected:
            raise StaleEditError(selected)

    snapshot = FileSnapshot(path, None, None)
    commit_changes([FileChange(snapshot, content.encode("utf-8"))], validate=validate)
    record_edits(
        [
            {
                "snapshot": snapshot,
                "existed_before": False,
                "resolved_path": path,
                "new_content": content,
            }
        ]
    )
    return path
