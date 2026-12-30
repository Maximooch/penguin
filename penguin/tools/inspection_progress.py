"""Bounded evidence of unproductive inspections within one Engine run."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .arbiter import is_read_only_shell_command
from .editing.metadata import retryable_edit_failure

if TYPE_CHECKING:
    from .runtime import ToolLoopIdentity

__all__ = [
    "InspectionProgress",
    "allow_repeated_tool_use",
    "allow_repeated_verification",
]

_READS = frozenset(
    {
        "read_file",
        "read",
        "find_file",
        "find_files",
        "list_files",
        "list_directory",
        "grep_search",
        "git_status",
        "git_diff",
        "search_files",
    }
)
_LAUNCHES = frozenset({"execute_command", "process_start", "process"})
_TEST_COMMAND = re.compile(
    r"^(?:(?:uv run\s+)?(?:python(?:3)?\s+-m\s+)?(?:pytest|unittest)"
    r"|(?:npm|pnpm|bun|yarn|go|cargo)\s+(?:run\s+)?test)(?:\s|$)"
)
_MAX_READS = 64
_REPEATS_BEFORE_NOTICE = 2


def _command(entry: dict[str, Any]) -> str:
    if entry["name"] not in _LAUNCHES:
        return ""
    fields = entry["fields"]
    args = entry.get("arguments")
    if isinstance(args, dict) and (
        args.get("process_id") or args.get("action") not in (None, "start", "run")
    ):
        return ""
    if fields.get("process_status") not in (None, "exited", "completed"):
        return ""
    return str(fields.get("command") or (args if isinstance(args, str) else "")).strip()


def allow_repeated_verification(identity: ToolLoopIdentity) -> bool:
    """Allow intentional regression runs, without exempting composite commands."""
    for entry in identity.entries:
        command = _command(entry)
        if not (
            entry["status"] in {"success", "completed"}
            and entry["fields"].get("returncode") in (None, 0)
            and _TEST_COMMAND.match(command)
            and not any(ch in command for ch in "|;&\n\r><\x60$")
        ):
            return False
    return bool(identity.entries)


def allow_repeated_tool_use(identity: ToolLoopIdentity) -> bool:
    """Allow verification or a turn consisting solely of correctable edits.

    The ordinary run limits still apply. Mixed batches, permission denials,
    partial rollbacks and uncertain write outcomes never receive this exemption.
    """
    if allow_repeated_verification(identity):
        return True
    return bool(identity.entries) and all(
        retryable_edit_failure(
            entry["name"], entry["status"], entry["fields"].get("failure_reason")
        )
        for entry in identity.entries
    )


def _read_key(entry: dict[str, Any]) -> bytes | None:
    fields = entry["fields"]
    if (
        entry["status"] not in {"success", "completed"}
        or fields.get("returncode") not in (None, 0)
        or fields.get("process_status") not in (None, "exited", "completed")
    ):
        return None
    command = _command(entry)
    if entry["name"] not in _READS and not (
        command and is_read_only_shell_command(command)
    ):
        return None
    # Retain only digests, never a command, path, output or invocation ID.
    query = {
        k: v
        for k, v in fields.items()
        if k not in {"process_id", "process_status", "returncode", "next_sequence"}
    }
    data = json.dumps(
        [entry["name"], entry.get("arguments"), query], sort_keys=True, default=str
    )
    return hashlib.sha256(data.encode()).digest()


@dataclass
class InspectionProgress:
    """Signal unchanged reads across reordered batches without blocking work."""

    _observations: dict[bytes, str] = field(default_factory=dict)
    _unchanged: int = 0
    _advised: bool = False

    def clear(self) -> None:
        """Drop prior observations at a new run or after a non-inspection."""
        self._observations.clear()
        self._unchanged = 0
        self._advised = False

    def observe(self, identity: ToolLoopIdentity) -> bool:
        """Offer a single advisory until new results, inputs or actions appear."""
        if not identity.entries or len(identity.entries) > _MAX_READS:
            self.clear()
            return False
        changed = False
        for entry in identity.entries:
            key = _read_key(entry)
            if key is None:
                self.clear()
                return False
            digest = entry["output_hash"]
            if self._observations.get(key) != digest:
                changed = True
                if (
                    key not in self._observations
                    and len(self._observations) >= _MAX_READS
                ):
                    self._observations.pop(next(iter(self._observations)))
                self._observations[key] = digest
        if changed:
            self._unchanged = 0
            self._advised = False
            return False
        self._unchanged += 1
        if self._advised or self._unchanged < _REPEATS_BEFORE_NOTICE:
            return False
        self._advised = True
        return True
