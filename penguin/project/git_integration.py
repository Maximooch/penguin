"""Local Git operations for existing task checkouts."""

from __future__ import annotations

from pathlib import Path

from .contribution_git import (
    CheckedOutRepository,
    ContributionError,
    LocalCheckout,
    hosted_execution,
)

__all__ = ["GitIntegration"]


class GitIntegration:
    """Read existing checkouts without initializing repositories or writing config."""

    def __init__(
        self, workspace_path: str | Path, repository: str | None = None
    ) -> None:
        self.workspace_path = Path(workspace_path).resolve()
        self.repository = repository

    def get_changed_files(self) -> list[str]:
        """Report the complete index and working tree delta, including deletions."""
        return list(LocalCheckout(self.workspace_path).changed_files())

    def get_current_branch(self) -> str:
        """Return an empty name for a detached checkout."""
        return LocalCheckout(self.workspace_path).git("branch", "--show-current")

    def _writable(self, branch: str) -> CheckedOutRepository:
        if hosted_execution() or not self.repository:
            raise ContributionError("Direct checkout writes require a local repository")
        if not branch or branch.startswith("-"):
            raise ContributionError("Supply a valid local feature branch")
        repo = CheckedOutRepository(self.workspace_path, self.repository)
        repo.git("check-ref-format", "refs/heads/" + branch)
        default = repo.default_branch()
        if not default or branch.lower() in {"main", "master", default.lower()}:
            raise ContributionError(
                "Verify the default branch and use a feature branch"
            )
        return repo

    def create_branch(self, branch_name: str, start_point: str = "HEAD") -> bool:
        """Create a new local branch at the current checkout without overwriting one."""
        if start_point != "HEAD":
            raise ContributionError("New branches must start at the active checkout")
        self._writable(branch_name).git("switch", "--create", branch_name)
        return True

    def commit(
        self, message: str, add_all: bool = False, *, paths: list[str] | None = None
    ) -> str:
        """Commit an explicitly checked local delta with an atomic ref update."""
        branch = self.get_current_branch()
        repo = self._writable(branch)
        if not message.strip() or not (paths or add_all):
            raise ContributionError("Specify a commit message and changed files")
        ref = "refs/heads/" + branch
        parent = repo.git("rev-parse", "--verify", ref)
        selected = paths or list(repo.changed_files())
        tree = repo.prepare_tree(parent, selected)
        if repo.git("branch", "--show-current") != branch:
            raise ContributionError("Checkout changed during preparation")
        # Normal local commit semantics update the real index as well. Refuse
        # unrelated changes and explicitly include only the requested paths.
        repo.git("add", "-A", "--", *selected)
        if repo.git("write-tree") != tree or repo.git("rev-parse", "HEAD") != parent:
            raise ContributionError("The checkout changed during staging")
        sha = repo.git("commit-tree", tree, "-p", parent, stdin=message + "\n")
        repo.git("update-ref", ref, sha, parent)
        return sha

    def push_branch(
        self,
        branch_name: str,
        remote_name: str = "origin",
        *,
        commit: str | None = None,
    ) -> bool:
        """Push only the current, verified non-default branch, without forcing."""
        repo = self._writable(branch_name)
        if remote_name != "origin" or self.get_current_branch() != branch_name:
            raise ContributionError("Select the current feature branch and origin")
        ref = "refs/heads/" + branch_name
        tip = repo.git("rev-parse", "--verify", ref)
        if commit is not None and tip != commit:
            raise ContributionError("The selected branch advanced after the commit")
        repo.git(
            "-c",
            "remote.origin.mirror=false",
            "push",
            "--no-follow-tags",
            "--recurse-submodules=no",
            "origin",
            f"{tip}:{ref}",
        )
        return True

    def checkout(self, branch_name: str) -> bool:
        """Switch to an existing local branch without force."""
        if hosted_execution() or branch_name.startswith("-"):
            raise ContributionError("Local branch switching is unavailable")
        repo = LocalCheckout(self.workspace_path)
        repo.git("check-ref-format", "refs/heads/" + branch_name)
        repo.git("switch", "--no-guess", branch_name)
        return True
