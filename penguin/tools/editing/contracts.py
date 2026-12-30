from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .metadata import EditMetadata

__all__ = ["EditOpType", "EditOperation", "FileEditResult"]

EditOpType = Literal[
    "write",
    "exact_replace",
    "apply_patch",
    "unified_diff",
    "replace_lines",
    "insert_lines",
    "delete_lines",
    "regex_replace",
    "multifile_patch",
]


@dataclass
class EditOperation:
    """Canonical description of one file edit request."""

    type: EditOpType
    path: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    backup: bool = True
    warnings: list[str] = field(default_factory=list)


@dataclass
class FileEditResult:
    """Canonical normalized result for file edit operations."""

    ok: bool
    files: list[str] = field(default_factory=list)
    message: str = ""
    diagnostics: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    backup_paths: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    edit: EditMetadata | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable representation of the edit result."""

        payload: dict[str, Any] = {
            "ok": self.ok,
            "files": list(self.files),
            "message": self.message,
            "diagnostics": dict(self.diagnostics),
            "backup_paths": list(self.backup_paths),
            "warnings": list(self.warnings),
            "error": self.error,
        }
        if self.edit is not None:
            payload.update(self.edit.to_dict())
        if self.data:
            payload["data"] = dict(self.data)
        return payload

    def render_legacy_output(self) -> str:
        """Return the transitional legacy tool output string."""

        legacy_output = self.data.get("legacy_output")
        if isinstance(legacy_output, str) and legacy_output:
            return legacy_output
        if self.message:
            return self.message
        if self.error:
            return self.error
        return json.dumps(self.to_dict())
