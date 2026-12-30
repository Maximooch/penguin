"""Source-free summaries shared by the edit service, replay and tool journal."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "EDIT_RESULT_TOOLS",
    "EditMetadata",
    "read_edit_metadata",
    "retryable_edit_failure",
]

EDIT_RESULT_TOOLS = frozenset(
    {
        "edit_file",
        "apply_patch",
        "write_file",
        "enhanced_write",
        "write_to_file",
        "patch_file",
        "patch_files",
    }
)
_RETRYABLE = frozenset(
    {
        "old_string_not_found",
        "ambiguous_match",
        "missing_context",
        "ambiguous_context",
        "markdown_validation",
        "stale_file",
    }
)
_FAILURES = _RETRYABLE | {
    "invalid_request",
    "invalid_patch",
    "read_failed",
    "path_denied",
    "no_changes",
    "write_failed",
    "rollback_incomplete",
    "timeout",
    "deprecated_operation",
    "edit_failed",
}


def retryable_edit_failure(name: str, status: str, reason: object) -> bool:
    """Only an identified, correctable failure of a canonical edit may retry."""
    return (
        name in {"edit_file", "apply_patch"}
        and status == "error"
        and isinstance(reason, str)
        and reason in _RETRYABLE
    )


@dataclass(frozen=True, slots=True)
class EditMetadata:
    """Describe a committed set of changes or a failed attempt without file text."""

    changed_files: tuple[str, ...] = ()
    diff_hashes: dict[str, str] = field(default_factory=dict)
    additions: int = 0
    deletions: int = 0
    failure_reason: str | None = None

    @classmethod
    def from_diffs(cls, diffs: dict[str, str]) -> EditMetadata:
        """Summarize each unified diff, excluding its two file header lines."""
        hashes: dict[str, str] = {}
        additions = deletions = 0
        for path, diff in diffs.items():
            hashes[path] = hashlib.sha256(
                diff.encode("utf-8", "surrogatepass")
            ).hexdigest()
            for line in diff.split("\n")[2:]:
                additions += line.startswith("+")
                deletions += line.startswith("-")
        return cls(tuple(diffs), hashes, additions, deletions)

    def to_dict(self) -> dict[str, Any]:
        """Give replay and persisted records the same JSON-safe fields."""
        return {
            "changed_files": list(self.changed_files),
            "diff_hashes": dict(self.diff_hashes),
            "diff_summary": {
                "files": len(self.changed_files),
                "additions": self.additions,
                "deletions": self.deletions,
            },
            "failure_reason": self.failure_reason,
        }

    def preview(self) -> str:
        """Avoid persisting a second copy of raw patch text in the journal."""
        if self.failure_reason:
            return f"Edit failed ({self.failure_reason})"
        return (
            f"{len(self.changed_files)} files changed, "
            f"+{self.additions} -{self.deletions}"
        )


def read_edit_metadata(name: str, output: object) -> EditMetadata | None:
    """Decode only recognized edit results. File reads can contain arbitrary JSON."""
    if name not in EDIT_RESULT_TOOLS:
        return None
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except (ValueError, RecursionError):
            return None
    if not isinstance(output, dict):
        return None
    if output.get("success") is False or output.get("error"):
        reason = output.get("failure_reason")
        if not isinstance(reason, str) or reason not in _FAILURES:
            reason = "timeout" if output.get("error") == "timeout" else "edit_failed"
        return EditMetadata(failure_reason=reason)
    if output.get("success") is not True:
        return None

    files = output.get("changed_files", output.get("files_edited"))
    if not isinstance(files, list) or not all(isinstance(p, str) for p in files):
        return None
    hashes = output.get("diff_hashes")
    summary = output.get("diff_summary")
    if not isinstance(hashes, dict) or not isinstance(summary, dict):
        # Older results have one combined diff. It identifies an individual
        # file precisely only when there was a single target.
        if len(files) == 1 and isinstance(output.get("diff"), str):
            return EditMetadata.from_diffs({files[0]: output["diff"]})
        return EditMetadata(tuple(files))
    valid_hashes = {
        path: digest
        for path in files
        if isinstance(digest := hashes.get(path), str)
        and re.fullmatch(r"[0-9a-f]{64}", digest)
    }

    def count(key: str) -> int:
        value = summary.get(key)
        return value if isinstance(value, int) and value >= 0 else 0

    return EditMetadata(
        tuple(files), valid_hashes, count("additions"), count("deletions")
    )
