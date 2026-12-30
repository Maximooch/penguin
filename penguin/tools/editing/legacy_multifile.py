"""Legacy multiedit compatibility helpers backed by support patch primitives."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from penguin.tools.core.support import (
    _apply_unified_diff,
    _strip_diff_fences,
    _strip_prefix,
)

from .git_patch import UnifiedSection, apply_git_patch, git_patch_requested
from .service import EditService
from .transaction import FileChange, FileSnapshot, commit_changes

logger = logging.getLogger(__name__)


@dataclass
class FileEdit:
    file_path: str
    diff_content: str
    backup_path: str | None = None
    original_bytes: bytes | None = None
    original_existed: bool = False
    applied: bool = False
    require_existing: bool = False


@dataclass
class MultiEditResult:
    success: bool
    files_edited: list[str]
    files_failed: list[str]
    error_messages: dict[str, str]
    backup_paths: dict[str, str]
    rollback_performed: bool = False
    details: dict[str, Any] = field(default_factory=dict)


class MultiEdit:
    """Parse the legacy section format and use the canonical edit transaction."""

    def __init__(self, workspace_root: str = ".") -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.service = EditService(str(self.workspace_root))

    def parse_multiedit_block(self, multiedit_content: str) -> list[FileEdit]:
        """Collect the per-file unified patches in input order."""
        edits: list[FileEdit] = []
        sections = re.split(
            r"(?:^|\n)(?![+\-@ ])([a-zA-Z0-9_./-]+):\n",
            multiedit_content,
        )

        for index in range(1, len(sections), 2):
            if index + 1 >= len(sections):
                continue
            filename = sections[index].strip()
            diff_content = sections[index + 1].lstrip("\n")
            file_path = self.workspace_root / filename
            edits.append(FileEdit(file_path=str(file_path), diff_content=diff_content))

        return edits

    def _target(self, edit: FileEdit) -> Path:
        path = self.service._resolve_target_path(edit.file_path)
        if not path.is_relative_to(self.workspace_root):
            raise ValueError("Multiedit target escapes workspace root")
        return path

    def create_backups(self, edits: list[FileEdit]) -> bool:
        """Preserve the old in-memory snapshot API for direct callers."""
        for edit in edits:
            try:
                original = FileSnapshot.read(self._target(edit))
            except (OSError, ValueError):
                logger.exception("Could not snapshot %s", edit.file_path)
                return False
            edit.original_bytes = original.data
            edit.original_existed = original.data is not None
        return True

    def rollback_changes(self, edits: list[FileEdit]) -> bool:
        """Restore manually marked compatibility edits without partial writes."""
        changes = []
        try:
            for edit in edits:
                if not edit.applied:
                    continue
                if edit.original_existed and edit.original_bytes is None:
                    return False
                current = FileSnapshot.read(self._target(edit))
                prior = edit.original_bytes if edit.original_existed else None
                if current.data != prior:
                    changes.append(FileChange(current, prior))
            commit_changes(changes)
        except (OSError, ValueError):
            logger.exception("Could not restore legacy multiedit")
            return False
        for edit in edits:
            edit.applied = False
        return True

    def cleanup_backups(self, edits: list[FileEdit]) -> None:
        """Release snapshots held for direct compatibility callers."""
        for edit in edits:
            edit.original_bytes = None
            edit.original_existed = False

    def _section(self, edit: FileEdit) -> UnifiedSection:
        """Validate the section and rebuild Git headers from the selected path."""
        target = self._target(edit)
        patch = _strip_diff_fences(edit.diff_content).strip("\r\n")
        hunk = re.search(r"^@@ ", patch, flags=re.M)
        if not hunk:
            raise ValueError(f"Missing unified hunk for {edit.file_path}")
        header, body = patch[: hunk.start()], patch[hunk.start() :]
        if re.search(r"^(?:diff --git |--- [^\n]*\n\+\+\+ )", body, flags=re.M):
            raise ValueError(
                "Multi-file patches are not supported by apply_diff_to_file"
            )
        lines = header.splitlines()
        old = [line[4:].strip() for line in lines if line.startswith("--- ")]
        new = [line[4:].strip() for line in lines if line.startswith("+++ ")]
        if len(old) != len(new) or len(old) > 1:
            raise ValueError(f"Invalid unified headers for {edit.file_path}")
        index = next((line for line in lines if line.startswith("index ")), "")
        for name in old + new:
            if name == "/dev/null":
                continue
            if self.service._resolve_target_path(_strip_prefix(name)) != target:
                raise ValueError(f"Header mismatch for {edit.file_path}")
        return UnifiedSection(
            relative=target.relative_to(self.workspace_root),
            body=body,
            creating=old == ["/dev/null"],
            deleting=new == ["/dev/null"],
            index=index,
        )

    def _plan(
        self, edits: list[FileEdit], sections: list[UnifiedSection]
    ) -> list[dict[str, Any]]:
        """Evaluate all hunks in memory and collapse repeated sections to one write."""
        plans: dict[Path, dict[str, Any]] = {}
        for edit, section in zip(edits, sections, strict=True):
            target = self.workspace_root / section.relative
            if target not in plans:
                snapshot, original = self.service._read_original(
                    target, required=edit.require_existing
                )
                plans[target] = {
                    "requested_path": edit.file_path,
                    "resolved_path": target,
                    "snapshot": snapshot,
                    "old_content": original,
                    "new_content": original if snapshot.data is not None else None,
                    "existed_before": snapshot.data is not None,
                }
            plan = plans[target]
            if section.creating and plan["new_content"] is not None:
                raise ValueError(f"Target already exists: {edit.file_path}")
            content = _apply_unified_diff(plan["new_content"] or "", section.body)
            if isinstance(content, dict):
                raise ValueError(f"{edit.file_path}: {content['error']}")
            if section.deleting and (content or plan["new_content"] is None):
                raise ValueError(f"Invalid deletion for {edit.file_path}")
            plan["new_content"] = None if section.deleting else content
        return list(plans.values())

    def apply_multiedit(
        self,
        multiedit_content: str,
        dry_run: bool = True,
    ) -> MultiEditResult:
        """Preflight and commit once. Never retry a failed patch against live files."""
        edits = self.parse_multiedit_block(multiedit_content)
        if not edits:
            return MultiEditResult(
                False,
                [],
                [],
                {"parse": "No valid file edits found in multiedit block"},
                {},
            )
        return self.apply_sections(edits, dry_run=dry_run)

    def apply_sections(
        self, edits: list[FileEdit], *, dry_run: bool, allow_git: bool = True
    ) -> MultiEditResult:
        """Apply validated sections through exactly one selected backend."""
        paths = [edit.file_path for edit in edits]
        try:
            sections = [self._section(edit) for edit in edits]
            if not dry_run and git_patch_requested() and not allow_git:
                raise ValueError(
                    "The requested Git backend is unavailable for this call"
                )
            if not dry_run and git_patch_requested():
                backend = apply_git_patch(self.workspace_root, sections)
                if backend is not None:
                    ok = backend["status"] == "success"
                    reason = backend.get("error") or backend.get("message")
                    return MultiEditResult(
                        ok,
                        backend.get("files", []),
                        [] if ok else paths,
                        {} if ok else {"apply": reason},
                        {},
                        details=backend,
                    )
            plans = self._plan(edits, sections)
        except (ValueError, OSError) as exc:
            details = (
                {"status": "error", "error": str(exc)} if git_patch_requested() else {}
            )
            return MultiEditResult(
                False, [], paths, {"apply": str(exc)}, {}, details=details
            )
        if dry_run:
            return MultiEditResult(True, paths, [], {}, {})
        result = self.service._commit_text_changes(
            plans, tool_name="multiedit", warnings=[], success_message="Applied edits"
        )
        if result.ok:
            files = result.data["resolved_files"]
            created = [
                str(plan["resolved_path"])
                for plan in plans
                if not plan["existed_before"] and plan["new_content"] is not None
            ]
            details = {"status": "success", "files": files, "created": created}
            if len(plans) == 1:
                details["newline_style"] = (
                    "CRLF" if plans[0]["snapshot"].encode("\n") == b"\r\n" else "LF"
                )
            return MultiEditResult(True, files, [], {}, {}, details=details)
        return MultiEditResult(
            False,
            result.data.get("rollback_failed", []),
            paths,
            {"apply": result.error or result.message},
            {},
            rollback_performed=result.data.get("rollback_performed", False),
        )


def apply_multiedit(
    multiedit_content: str,
    dry_run: bool = True,
    workspace_root: str = ".",
) -> MultiEditResult:
    """Use a per-call workspace, including during concurrent invocations."""
    return MultiEdit(workspace_root).apply_multiedit(multiedit_content, dry_run)


__all__ = [
    "FileEdit",
    "MultiEdit",
    "MultiEditResult",
    "apply_multiedit",
]
