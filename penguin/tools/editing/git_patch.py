"""Opt-in, local-only Git application for compatibility unified patches."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from penguin.system.tool_environment import build_tool_environment

from .transaction import FileSnapshot

__all__ = ["UnifiedSection", "apply_git_patch", "git_patch_requested"]

_SHADOW = ".penguin_shadow_worktree"


def _enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def git_patch_requested() -> bool:
    """Return whether a caller explicitly selected an optional Git backend."""
    return _enabled("PENGUIN_PATCH_ROBUST") or _enabled("PENGUIN_PATCH_SHADOW")


@dataclass(frozen=True, slots=True)
class UnifiedSection:
    """One validated, workspace-relative file and its unified hunks."""

    relative: Path
    body: str
    creating: bool = False
    deleting: bool = False
    index: str = ""

    def git_diff(self) -> str:
        """Regenerate headers from the approved target, preserving Git blob IDs."""
        name = self.relative.as_posix()
        before = "/dev/null" if self.creating else f"a/{name}"
        after = "/dev/null" if self.deleting else f"b/{name}"
        preamble = ""
        if self.index:
            if not re.fullmatch(
                r"index [a-fA-F0-9]+\.\.[a-fA-F0-9]+(?: [0-7]{6})?", self.index
            ):
                raise ValueError("Invalid Git index header")
            preamble = f"diff --git a/{name} b/{name}\n{self.index}\n"
        body = self.body.rstrip("\n")
        return f"{preamble}--- {before}\n+++ {after}\n{body}\n"


def _git(
    root: Path, *args: str, data: bytes | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    """Run one local Git command with explicit environment and literal paths."""
    env = build_tool_environment()
    # Do not inherit an unrelated index, checkout, or remote transport.
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(name, None)
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(root), *args],
        env=env,
        input=data,
        capture_output=True,
        check=False,
    )
    if check and result.returncode:
        raise ValueError(_error(result))
    return result


def _error(result: subprocess.CompletedProcess[bytes]) -> str:
    return (result.stderr or result.stdout).decode("utf-8", "replace").strip()[
        :1024
    ] or "Git patch failed"


def _output(root: Path, *args: str) -> str:
    return _git(root, *args).stdout.decode("utf-8", "replace").strip()


def _shadow(root: Path) -> tuple[Path, str]:
    """Create or reuse a clean linked checkout. Never update it from a remote."""
    checkout = root / _SHADOW
    if checkout.resolve() != checkout:
        raise ValueError("Shadow worktree path is redirected")
    if checkout.exists():
        worktrees = _output(root, "worktree", "list", "--porcelain", "-z")
        known = {
            Path(field[9:]).resolve()
            for field in worktrees.split("\0")
            if field.startswith("worktree ")
        }
        if checkout not in known:
            raise ValueError("Shadow directory is not a linked checkout of this repo")
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if (
            Path(_output(checkout, "rev-parse", "--show-toplevel")).resolve()
            != checkout
            or Path(_output(checkout, *common)).resolve()
            != Path(_output(root, *common)).resolve()
        ):
            raise ValueError("Shadow checkout no longer belongs to this repo")
        if _output(checkout, "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("Shadow worktree has uncommitted changes")
    branch = os.environ.get("PENGUIN_PATCH_BRANCH") or (
        f"penguin/checkpoints/waddle-{datetime.now():%Y%m%d_%H%M%S}"
    )
    if branch.startswith("-"):
        raise ValueError("Invalid shadow branch")
    _git(root, "check-ref-format", f"refs/heads/{branch}")
    if _git(
        root, "rev-parse", "--verify", f"refs/heads/{branch}", check=False
    ).returncode:
        _git(root, "branch", branch, "HEAD")
    if checkout.exists():
        _git(checkout, "switch", branch)
    else:
        _git(root, "worktree", "add", str(checkout), branch)
    return checkout, branch


def apply_git_patch(
    root: Path, sections: list[UnifiedSection]
) -> dict[str, Any] | None:
    """Apply at most once and expose any Git conflict without replaying it.

    Return None only when ordinary in-memory editing is selected before Git
    has acted. A requested shadow checkout can never fall back to live files.
    """
    if not git_patch_requested():
        return None
    shadow = _enabled("PENGUIN_PATCH_SHADOW")
    three_way = _enabled("PENGUIN_PATCH_THREEWAY")
    try:
        in_repo = _output(root, "rev-parse", "--is-inside-work-tree") == "true"
    except (FileNotFoundError, ValueError):
        in_repo = False
    if not in_repo:
        if shadow:
            raise ValueError("Shadow patches require a Git worktree")
        return None

    data = "".join(section.git_diff() for section in sections).encode("utf-8")
    extra: dict[str, Any] = {}
    if shadow:
        root, branch = _shadow(root)
        extra.update(branch=branch, worktree=str(root))
    paths = list(dict.fromkeys(section.relative for section in sections))
    snapshots = [FileSnapshot.read(root / path) for path in paths]
    check = _git(root, "apply", "--check", "-", data=data, check=False)
    if check.returncode and (not three_way or shadow):
        return {"status": "error", "error": _error(check), **extra}
    for snapshot in snapshots:
        snapshot.verify()
    options = ["--3way"] if three_way else []
    applied = _git(root, "apply", *options, "-", data=data, check=False)
    names = [path.as_posix() for path in paths]
    if applied.returncode:
        conflicts = _output(
            root, "diff", "--name-only", "--diff-filter=U", "--", *names
        )
        if conflicts:
            return {
                "status": "conflict",
                "conflicted": conflicts.splitlines(),
                "message": _error(applied),
                **extra,
            }
        return {"status": "error", "error": _error(applied), **extra}
    if shadow:
        message = os.getenv("PENGUIN_PATCH_COMMIT_MSG", "Penguin multiedit checkpoint")
        _git(root, "add", "--", *names)
        _git(root, "commit", "--only", "-m", message, "--", *names)
        extra["commit"] = _output(root, "rev-parse", "HEAD")
    return {
        "status": "success",
        "files": [str(snapshot.path) for snapshot in snapshots],
        "created": [str(s.path) for s in snapshots if s.data is None],
        **extra,
    }
