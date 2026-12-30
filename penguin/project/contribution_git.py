"""Resolve a Git checkout and prepare a contribution without switching branches."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from penguin.system.execution_context import get_current_execution_context
from penguin.system.tool_environment import hosted_tools_enabled
from penguin.utils.errors import PenguinError

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "CheckedOutRepository",
    "ContributionError",
    "LocalCheckout",
    "effective_checkout",
    "github_repository",
    "hosted_execution",
]

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+")
_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com(?::22)?/)"
    r"([^/]+/[^/]+?)(?:\.git)?/?",
    re.IGNORECASE,
)


class ContributionError(PenguinError):
    """A safe diagnostic describing a failed contribution prerequisite."""


def github_repository(remote: str) -> str:
    """Return a canonical repository slug without reflecting credentials or URLs."""
    match = _REMOTE.fullmatch(remote)
    name = match[1] if match else ""
    if not _NAME.fullmatch(name) or name.split("/")[-1] in (".", ".."):
        raise ContributionError("Expected a credential-free GitHub repository remote")
    return name.lower()


def hosted_execution() -> bool:
    """Never use personal or installation credentials inside hosted execution."""
    from .contribution_remote import current_contribution

    return current_contribution() is not None or hosted_tools_enabled()


def effective_checkout() -> Path:
    """Honor the active execution root even when the process started elsewhere."""
    context = get_current_execution_context()
    root = None
    if context is not None:
        root = context.project_root or context.directory or context.workspace_root
    if not root:
        from penguin.config import get_project_config_paths

        root = get_project_config_paths(os.environ.get("PENGUIN_CWD"))["project_root"]
    return Path(root).expanduser().resolve(strict=True)


class LocalCheckout:
    """Existing local Git worktree scoped to the execution root."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)
        context = get_current_execution_context()
        if context:
            if (
                context.project_root
                and self.root != Path(context.project_root).resolve()
            ):
                raise ContributionError("Checkout is outside the active project")
            if context.allowed_roots is not None and not any(
                self.root.is_relative_to(Path(folder).resolve())
                for folder in context.allowed_roots
            ):
                raise ContributionError("Checkout is outside the execution grant")
        top = Path(self.git("rev-parse", "--show-toplevel")).resolve()
        if top != self.root:
            raise ContributionError("Select the repository root as the checkout")
        self.git_dir = Path(self.git("rev-parse", "--absolute-git-dir")).resolve()
        if hosted_execution():
            workspace = (
                Path(context.workspace_root).resolve()
                if (context and context.workspace_root)
                else self.root
            )
            if not any(self.git_dir.is_relative_to(p) for p in (self.root, workspace)):
                raise ContributionError("Git metadata is outside the hosted workspace")
            if self.git(
                "config",
                "--name-only",
                "--get-regexp",
                "^filter[.].*[.](clean|process|smudge)$",
                optional=True,
            ):
                raise ContributionError(
                    "Hosted repositories cannot use external filters"
                )

    def git(
        self,
        *args: str,
        index: Path | None = None,
        optional: bool = False,
        stdin: str | None = None,
    ) -> str:
        """Run Git only in the selected checkout, keeping raw errors private."""
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        if hosted_execution():
            # No inherited helper or Git runtime credentials in hosted operations.
            env = {
                key: value
                for key, value in env.items()
                if key.upper()
                in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR"}
            }
            env.update(
                {
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_ALLOW_PROTOCOL": "",
                    "GIT_NO_LAZY_FETCH": "1",
                    "GIT_AUTHOR_NAME": "Penguin",
                    "GIT_COMMITTER_NAME": "Penguin",
                    "GIT_AUTHOR_EMAIL": "penguin@example.invalid",
                    "GIT_COMMITTER_EMAIL": "penguin@example.invalid",
                }
            )
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_NO_REPLACE_OBJECTS"] = "1"
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env["GIT_LITERAL_PATHSPECS"] = "1"
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        try:
            command = subprocess.run(
                [
                    "git",
                    "--no-pager",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.hooksPath=" + os.devnull,
                    "-c",
                    "credential.useHttpPath=true",
                    "-c",
                    "http.followRedirects=false",
                    *args,
                ],
                input=stdin.encode() if stdin is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.root,
                env=env,
                timeout=90,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContributionError(
                "Git could not complete the requested operation"
            ) from exc
        if optional and command.returncode == 1:
            return ""
        if command.returncode:
            raise ContributionError(f"Git {args[0]} did not complete successfully")
        return command.stdout.decode("utf-8", errors="strict").rstrip("\n")

    def changed_files(self) -> tuple[str, ...]:
        """Include staged and unstaged changes, deletions and both sides of renames."""
        raw = self.git(
            "status",
            "--porcelain=v1",
            "--no-renames",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )
        result = []
        for record in raw.split("\0"):
            if not record:
                continue
            status, path = record[:2], record[3:]
            if status != "??" and (
                "U" in status or status.strip() in {"AA", "DD"} or " " not in status
            ):
                raise ContributionError(
                    "Resolve partial staging and merge conflicts first"
                )
            result.append(path)
        return tuple(sorted(result))


class CheckedOutRepository(LocalCheckout):
    """Local checkout with explicit root, single remote and private staging index."""

    def __init__(self, root: Path, repository: str) -> None:
        if not _NAME.fullmatch(repository) or repository.split("/")[-1] in (".", ".."):
            raise ContributionError("Invalid GitHub repository name")
        self.name = repository.lower()
        super().__init__(root)
        self.verify_remote()

    def verify_remote(self) -> None:
        """Check both fetch and push destinations, including expanded URL rules."""
        for options in ((), ("--push",)):
            values = self.git(
                "remote", "get-url", *options, "--all", "origin"
            ).splitlines()
            if len(values) != 1 or github_repository(values[0]) != self.name:
                raise ContributionError(
                    "Git origin does not match the selected repository"
                )

    def default_branch(self) -> str | None:
        """Find the tracked origin default without guessing a branch or fetching."""
        value = self.git(
            "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", optional=True
        )
        prefix = "refs/remotes/origin/"
        if value.startswith(prefix) and value[len(prefix) :]:
            return value[len(prefix) :]
        return None

    def prepare_tree(self, parent: str, paths: Sequence[str]) -> str:
        """Stage exactly the validated set into a disposable index."""
        if not paths or self.changed_files() != tuple(sorted(paths)):
            raise ContributionError("Changed files differ from the verified file list")
        self._verify_paths(paths)
        # Custom clean/smudge commands are repository-specific and require review.
        if self.git(
            "config", "--get-regexp", "^filter[.].*[.](clean|process)$", optional=True
        ) and any(
            value not in {"unspecified", "unset"}
            for value in self.git("check-attr", "-z", "filter", "--", *paths).split(
                "\0"
            )[2::3]
        ):
            raise ContributionError("External Git filters require manual review")
        with tempfile.TemporaryDirectory() as scratch:
            index = Path(scratch) / "index"
            self.git("read-tree", parent, index=index)
            self.git("add", "-A", "--", *paths, index=index)
            tree = self.git("write-tree", index=index)
        self.verify_tree(parent, tree, paths)
        return tree

    def _verify_paths(self, paths: Sequence[str]) -> None:
        for name in paths:
            path = PurePosixPath(name)
            if (
                not name
                or name != str(path)
                or name == "."
                or ":" in name
                or any(ord(c) < 32 for c in name)
                or path.is_absolute()
                or ".." in path.parts
                or "\\" in name
                or any(
                    p.lower() in {".git", ".gitmodules", ".env"}
                    or p.lower().startswith(".env.")
                    for p in path.parts
                )
                or not (self.root / name).resolve().is_relative_to(self.root)
            ):
                raise ContributionError("Contribution includes an unsafe file path")

    def verify_tree(self, parent: str, tree: str, paths: Sequence[str]) -> None:
        """Verify a prepared tree on each use, even after a clean restart."""
        self._verify_paths(paths)
        if self.git("cat-file", "-t", tree) != "tree" or not paths:
            raise ContributionError("Invalid contribution tree")
        staged = self.git(
            "diff-tree",
            "--no-commit-id",
            "-r",
            "--no-renames",
            "--name-only",
            "-z",
            parent,
            tree,
        )
        if set(staged.rstrip("\0").split("\0")) != set(paths):
            raise ContributionError("Staged contribution changed during preparation")
        for revision in (parent, tree):
            entries = self.git("ls-tree", "-r", "-z", revision, "--", *paths)
            if any(
                item.startswith(("160000 ", "120000 ")) for item in entries.split("\0")
            ):
                raise ContributionError("Submodules and symlinks require manual review")

    def prepared_commit(
        self, *, branch: str, parent: str, tree: str, message: str
    ) -> str:
        """Recover an already created commit or create the new ref atomically."""
        ref = f"refs/heads/{branch}"
        self.git("check-ref-format", ref)
        existing = self.git("rev-parse", "--verify", "--quiet", ref, optional=True)
        if existing:
            actual = self.git("show", "-s", "--format=%T%n%P%n%B", existing)
            if actual != f"{tree}\n{parent}\n{message}".rstrip("\n"):
                raise ContributionError("A different commit already owns the branch")
            return existing
        commit = self.git("commit-tree", tree, "-p", parent, stdin=message + "\n")
        self.git("update-ref", ref, commit, "0" * len(commit))
        return commit

    def publish_new_branch(self, branch: str, commit: str) -> None:
        """Publish only a new feature ref. A racing writer cannot be overwritten."""
        if hosted_execution() or not branch.startswith("penguin/task-"):
            raise ContributionError("Direct branch publication is not allowed")
        self.verify_remote()
        ref = "refs/heads/" + branch
        self.git("check-ref-format", ref)
        if self.git("rev-parse", "--verify", ref) != commit:
            raise ContributionError("Prepared commit changed before publication")
        self.git(
            "-c",
            "remote.origin.mirror=false",
            "push",
            "--no-follow-tags",
            "--recurse-submodules=no",
            f"--force-with-lease={ref}:",
            "origin",
            f"{commit}:{ref}",
        )
