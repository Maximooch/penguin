"""Stable contribution identities for repository tools and library callers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.system.execution_context import get_current_execution_context

from .contribution_git import (
    CheckedOutRepository,
    ContributionError,
    effective_checkout,
)
from .contribution_remote import current_contribution
from .git_manager import GitManager

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "RepositoryConfig",
    "RepositoryManager",
    "get_penguin_repository_manager",
    "get_test_repository_manager",
]


@dataclass(frozen=True)
class RepositoryConfig:
    """Select a checkout and optionally require a specific base branch."""

    name: str
    owner: str
    local_path: Path
    default_branch: str | None = None

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full_name}"


@dataclass(frozen=True)
class _Request:
    id: str
    project_id: str
    title: str
    description: str


class RepositoryManager:
    """Bind tool intent to a checkout without creating project data."""

    def __init__(self, config: RepositoryConfig) -> None:
        self.config = config
        self.checkout = CheckedOutRepository(config.local_path, config.full_name)
        self.local_path = self.checkout.root
        self.git_manager = GitManager(
            self.local_path, repo_owner_and_name=config.full_name
        )

    def _request(
        self, kind: str, title: str, description: str, paths: list[str] | None
    ) -> tuple[_Request, dict[str, Any]]:
        if not title.strip() or not paths:
            raise ContributionError("Provide a title and exact changed paths")
        ctx = get_current_execution_context()
        binding = current_contribution()
        if binding:
            # The host's identifier survives tool-call and worker replacement.
            key = binding.grant.contribution_id
        else:
            key = (ctx.tool_call_id or ctx.request_id) if ctx else None
        intent = json.dumps(
            [self.checkout.name, kind, key or [title, description, sorted(paths)]]
        )
        identifier = hashlib.sha256(intent.encode()).hexdigest()[:32]
        return (
            _Request(identifier, kind, title, description),
            {
                "validated": True,
                "changed_files": paths,
                "expected_base": self.config.default_branch,
            },
        )

    def publish(
        self, kind: str, title: str, description: str, paths: list[str]
    ) -> dict[str, Any]:
        """Run a synchronous request without opening a nested event loop."""
        return self.git_manager.publish_validated(
            *self._request(kind, title, description, paths)
        )

    async def create_improvement_pr(
        self,
        title: str,
        description: str,
        file_changes: list[str],
        branch_prefix: str = "feature/penguin-improvement",
    ) -> dict[str, Any]:
        """Publish improvements. Branch names are derived from the contribution ID."""
        result = await self.git_manager.create_pr_for_task(
            *self._request("improvement", title, description, file_changes)
        )
        return {**result, "file_changes": file_changes, "improvement_type": "automated"}

    async def create_feature_pr(
        self,
        feature_name: str,
        feature_description: str,
        implementation_notes: str = "",
        files_modified: list[str] | None = None,
    ) -> dict[str, Any]:
        """Publish the specified feature files as a draft."""
        result = await self.git_manager.create_pr_for_task(
            *self._request(
                "feature",
                f"Add {feature_name}",
                f"{feature_description}\n\n{implementation_notes}",
                files_modified,
            )
        )
        return {**result, "feature_name": feature_name}

    async def create_bugfix_pr(
        self,
        bug_description: str,
        fix_description: str,
        files_fixed: list[str] | None = None,
    ) -> dict[str, Any]:
        """Publish the specified bug fix as a draft."""
        result = await self.git_manager.create_pr_for_task(
            *self._request(
                "bugfix",
                f"Fix {bug_description[:100]}",
                f"{bug_description}\n\n{fix_description}",
                files_fixed,
            )
        )
        return {**result, "bug_type": "fix"}

    def get_repository_status(self) -> dict[str, Any]:
        """Inspect the selected checkout without connecting to GitHub."""
        repo = self.checkout
        repo.verify_remote()
        changes = list(repo.changed_files())
        binding = current_contribution()
        if binding:
            binding.require(repo.root, "inspect")
            binding.grant.target.validate(repo)
        return {
            "repository": repo.name,
            "local_path": str(repo.root),
            "current_branch": repo.git("branch", "--show-current"),
            "default_branch": binding.grant.target.base
            if binding
            else repo.default_branch(),
            "changed_files": changes,
            "has_changes": bool(changes),
            "github_configured": binding is not None
            or self.git_manager.github is not None,
        }


def get_penguin_repository_manager() -> RepositoryManager:
    """Select Penguin only when the execution checkout matches."""
    return RepositoryManager(
        RepositoryConfig("penguin", "Maximooch", effective_checkout())
    )


def get_test_repository_manager() -> RepositoryManager:
    """Select the test repository only when the execution checkout matches."""
    return RepositoryManager(
        RepositoryConfig("penguin-test-repo", "Maximooch", effective_checkout())
    )
