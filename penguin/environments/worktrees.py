"""Managed, detached Git worktrees with conservative review and cleanup."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.environments.models import (
    CheckoutReview,
    EnvironmentConflict,
    EnvironmentFailure,
)
from penguin.environments.store import identity, indirect

if TYPE_CHECKING:
    from penguin.environments.models import ExecutionEnvironment
    from penguin.environments.store import EnvironmentStore

__all__ = ["GitWorktrees"]

_OUTPUT_LIMIT = 4 * 1024 * 1024
_REVIEW_PATHS = 200
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_UNSAFE_CONFIG = (
    r"^(filter\..*\.(smudge|clean|process)|include\.path|includeif\..*\.path|"
    r"core\.worktree|extensions\.worktreeconfig|core\.attributesfile)$"
)


def _pointer(path: Path) -> str:
    if indirect(path) or not path.is_file() or path.stat().st_size > 8192:
        raise EnvironmentFailure("Invalid Git administration pointer")
    return path.read_text(encoding="utf-8").rstrip("\r\n")


def _child_environment() -> dict[str, str]:
    """Only pass OS essentials and trusted Git controls to Git."""
    keys = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")
    return {
        **{key: os.environ[key] for key in keys if key in os.environ},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "none",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }


class GitWorktrees:
    """Never run a shell, create a branch, use force or modify the source index."""

    def __init__(self, store: EnvironmentStore) -> None:
        self.store = store
        self.no_hooks = store.directory / "disabled-hooks"

    def _git(self, directory: Path, *args: str, allow_absent: bool = False) -> bytes:
        if self.no_hooks.exists() or indirect(self.no_hooks):
            raise EnvironmentFailure("Git hook override directory must stay absent")
        binary = shutil.which("git")
        if not binary or not Path(binary).is_absolute():
            raise EnvironmentFailure("Git is unavailable")
        executable = Path(binary).resolve()
        if executable.is_relative_to(directory) or executable.is_relative_to(
            self.store.directory
        ):
            raise EnvironmentFailure("Use a Git executable outside the checkout")
        command = [
            str(executable),
            "--no-pager",
            "-c",
            f"core.hooksPath={self.no_hooks.as_posix()}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "credential.helper=",
            "-c",
            "submodule.recurse=false",
            "-c",
            "protocol.allow=never",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            *args,
        ]
        try:
            with tempfile.TemporaryFile() as output:
                completed = subprocess.run(
                    command,
                    cwd=directory,
                    env=_child_environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                    check=False,
                )
                if completed.returncode and not (
                    allow_absent and completed.returncode == 1
                ):
                    raise EnvironmentFailure(
                        f"Git {args[0]} could not verify or update this checkout"
                    )
                output.seek(0)
                data = output.read(_OUTPUT_LIMIT + 1)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EnvironmentFailure("Unable to complete local Git operation") from exc
        if len(data) > _OUTPUT_LIMIT:
            raise EnvironmentFailure("Git review exceeds the local inspection limit")
        return data

    def _root(self, source: Path) -> Path:
        """Reject external checkout filters and included configuration."""
        identity(source)
        marker = source / ".git"
        if indirect(marker) or not marker.exists():
            raise EnvironmentFailure("Worktrees require the root of a Git checkout")
        if self._git(
            source,
            "config",
            "--local",
            "--no-includes",
            "--name-only",
            "--get-regexp",
            _UNSAFE_CONFIG,
            allow_absent=True,
        ):
            raise EnvironmentFailure(
                "Repository uses unsupported checkout filters or configuration"
            )
        root = self._git(source, "rev-parse", "--show-toplevel").rstrip(b"\r\n")
        if Path(os.fsdecode(root)) != source:
            raise EnvironmentFailure("Use the repository root as the source directory")
        common = Path(
            os.fsdecode(
                self._git(
                    source, "rev-parse", "--path-format=absolute", "--git-common-dir"
                ).rstrip(b"\r\n")
            )
        )
        identity(common)
        if marker.is_file():
            pointer = _pointer(marker)
            admin = Path(pointer.removeprefix("gitdir: "))
            if (
                not pointer.startswith("gitdir: ")
                or admin.parent != common / "worktrees"
                or not admin.is_dir()
                or admin.resolve() != admin
                or Path(_pointer(admin / "gitdir")) != marker
            ):
                raise EnvironmentFailure("Unregistered Git worktree source")
        elif marker != common:
            raise EnvironmentFailure("Git source does not own the common directory")
        return common

    def _head(self, directory: Path) -> str:
        oid = (
            self._git(directory, "rev-parse", "--verify", "HEAD^{commit}")
            .strip()
            .decode("ascii")
        )
        if not _COMMIT.fullmatch(oid):
            raise EnvironmentFailure("A committed Git HEAD is required")
        return oid

    def inspect_source(self, source: Path) -> tuple[str, bool]:
        """A dirty source is left intact. Only committed HEAD is included."""
        self._root(source)
        head = self._head(source)
        dirty = self._git(
            source, "status", "--porcelain=v1", "-z", "--untracked-files=normal"
        )
        return head, bool(dirty)

    def create(self, record: ExecutionEnvironment) -> None:
        """Create exactly one private checkout at the previously recorded commit."""
        source = Path(record.source)
        target = self.store.checkout_path(record.environment_id)
        if identity(source) != record.source_identity or record.directory != str(
            target
        ):
            raise EnvironmentFailure("Checkout provenance changed during creation")
        if target.exists() or indirect(target):
            raise EnvironmentConflict("Managed checkout path is already in use")
        if not record.base_commit or not _COMMIT.fullmatch(record.base_commit):
            raise EnvironmentFailure("Missing checkout base")
        self._root(source)
        self._git(
            source,
            "worktree",
            "add",
            "--quiet",
            "--detach",
            "--",
            str(target),
            record.base_commit,
        )

    def verify(self, record: ExecutionEnvironment) -> str:
        """Check both Git backlinks before running commands in a managed checkout."""
        source = Path(record.source)
        directory = self.store.checkout_path(record.environment_id)
        if (
            Path(record.directory) != directory
            or identity(source) != record.source_identity
        ):
            raise EnvironmentFailure("Environment no longer matches its source")
        current = identity(directory)
        if record.directory_identity and current != record.directory_identity:
            raise EnvironmentFailure("Worktree was replaced")
        common = self._root(source)
        admin = common / "worktrees" / record.environment_id
        signature = hashlib.sha256(
            f"{common}\0{identity(common)}\0{identity(admin)}".encode()
        ).hexdigest()
        if record.git_identity and signature != record.git_identity:
            raise EnvironmentFailure("Git administration directory was replaced")
        marker = directory / ".git"
        pointer = _pointer(marker)
        if (
            not pointer.startswith("gitdir: ")
            or Path(pointer[8:]) != admin
            or Path(_pointer(admin / "gitdir")) != marker
            or (admin / _pointer(admin / "commondir")).resolve() != common
        ):
            raise EnvironmentFailure("Worktree registration changed")
        if self._root(directory) != common:
            raise EnvironmentFailure("Worktree belongs to another repository")
        return signature

    def review(
        self, record: ExecutionEnvironment
    ) -> tuple[CheckoutReview, dict[str, Any]]:
        """Inventory tracked and untracked work without touching the index."""
        self.verify(record)
        directory = Path(record.directory)
        base_commit = record.base_commit or ""
        if not _COMMIT.fullmatch(base_commit):
            raise EnvironmentFailure("Invalid checkout base")

        def names(*args: str) -> set[bytes]:
            return set(self._git(directory, *args).split(b"\0")) - {b""}

        common = ("--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z")
        tracked = names("diff", *common, base_commit, "--")
        tracked.update(names("diff", "--cached", *common, base_commit, "--"))
        untracked = names("ls-files", "--others", "--exclude-standard", "-z")
        ignored = names("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
        head = self._head(directory)
        detached = not self._git(
            directory, "symbolic-ref", "-q", "HEAD", allow_absent=True
        )
        review = CheckoutReview(
            tracked=len(tracked),
            untracked=len(untracked),
            ignored=len(ignored),
            head_changed=head != base_commit,
            detached=detached,
            inspected=True,
        )
        details = {
            "head": head,
            "paths": [
                {
                    "path": path.decode("utf-8", "replace"),
                    "kind": "untracked" if path in untracked else "tracked",
                }
                for path in sorted(tracked | untracked)[:_REVIEW_PATHS]
            ],
            "truncated": len(tracked | untracked) > _REVIEW_PATHS,
        }
        return review, details

    def remove(self, record: ExecutionEnvironment) -> None:
        """Only remove the original detached worktree after a final clean inspection."""
        review, _ = self.review(record)
        if not review.clean:
            raise EnvironmentConflict("Checkout contains work or its HEAD has changed")
        directory = Path(record.directory)
        index = self._git(directory, "ls-files", "-v", "-z")
        if any(entry and not entry.startswith(b"H ") for entry in index.split(b"\0")):
            raise EnvironmentConflict("Checkout has hidden or unresolved index entries")
        self.verify(record)
        self._git(Path(record.source), "worktree", "remove", "--", str(directory))
