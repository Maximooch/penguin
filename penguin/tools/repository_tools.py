"""Repository tools scoped to the active execution checkout."""

from __future__ import annotations

import json

from penguin.project.contribution_git import (
    ContributionError,
    effective_checkout,
    hosted_execution,
)
from penguin.project.contribution_remote import current_contribution
from penguin.project.repository_manager import RepositoryConfig, RepositoryManager

__all__ = [
    "REPOSITORY_TOOLS",
    "commit_and_push_changes",
    "create_and_switch_branch",
    "create_bugfix_pr",
    "create_feature_pr",
    "create_improvement_pr",
    "get_repository_status",
]


def _get_repository_manager(repo_owner: str, repo_name: str) -> RepositoryManager:
    root = effective_checkout()
    if hosted_execution():
        binding = current_contribution()
        if (
            binding is None
            or binding.grant.target.repository.lower()
            != f"{repo_owner}/{repo_name}".lower()
        ):
            raise ContributionError("A matching hosted repository grant is required")
        binding.require(root, "inspect")
    return RepositoryManager(RepositoryConfig(repo_name, repo_owner, root))


def _files(value: str | None) -> list[str]:
    paths = [part.strip() for part in (value or "").split(",")]
    if not all(paths) or len(set(paths)) != len(paths):
        raise ContributionError(
            "Provide an exact comma-separated list of changed files"
        )
    return paths


def _draft(
    owner: str, repo: str, kind: str, title: str, description: str, files: str | None
) -> str:
    result = _get_repository_manager(owner, repo).publish(
        kind, title, description, _files(files)
    )
    if result["status"] not in {"created", "already_exists"}:
        raise ContributionError(
            result["message"],
            code=result["status"],
            suggested_action="reconcile"
            if result["status"] == "outcome_unknown"
            else "inspect",
        )
    return json.dumps(result, sort_keys=True)


def create_improvement_pr(
    repo_owner: str,
    repo_name: str,
    title: str,
    description: str,
    files_changed: str | None = None,
) -> str:
    """Publish the verified improvement as a draft and return its receipt."""
    return _draft(
        repo_owner, repo_name, "improvement", title, description, files_changed
    )


def create_feature_pr(
    repo_owner: str,
    repo_name: str,
    feature_name: str,
    description: str,
    implementation_notes: str = "",
    files_modified: str | None = None,
) -> str:
    """Publish the verified feature as a draft and return its receipt."""
    return _draft(
        repo_owner,
        repo_name,
        "feature",
        f"Add {feature_name}",
        f"{description}\n\n{implementation_notes}",
        files_modified,
    )


def create_bugfix_pr(
    repo_owner: str,
    repo_name: str,
    bug_description: str,
    fix_description: str,
    files_fixed: str | None = None,
) -> str:
    """Publish the verified bug fix as a draft and return its receipt."""
    return _draft(
        repo_owner,
        repo_name,
        "bugfix",
        f"Fix {bug_description[:100]}",
        f"{bug_description}\n\n{fix_description}",
        files_fixed,
    )


def get_repository_status(repo_owner: str, repo_name: str) -> str:
    """Inspect only the selected checkout without connecting to GitHub."""
    return json.dumps(
        _get_repository_manager(repo_owner, repo_name).get_repository_status(),
        sort_keys=True,
    )


def commit_and_push_changes(
    repo_owner: str,
    repo_name: str,
    commit_message: str,
    files_to_add: str | None = None,
) -> str:
    """Publish an explicit change set to an existing local feature branch."""
    integration = _get_repository_manager(
        repo_owner, repo_name
    ).git_manager.git_integration
    branch = integration.get_current_branch()
    sha = integration.commit(commit_message, paths=_files(files_to_add))
    try:
        integration.push_branch(branch, commit=sha)
    except ContributionError as exc:
        raise ContributionError(
            f"Local commit {sha} exists. Inspect the remote branch before retrying",
            code="outcome_unknown",
            suggested_action="reconcile",
        ) from exc
    return json.dumps({"status": "pushed", "commit_sha": sha, "branch": branch})


def create_and_switch_branch(repo_owner: str, repo_name: str, branch_name: str) -> str:
    """Create a local feature branch without overwriting any existing branch."""
    integration = _get_repository_manager(
        repo_owner, repo_name
    ).git_manager.git_integration
    integration.create_branch(branch_name)
    return json.dumps({"status": "created", "branch": branch_name})


REPOSITORY_TOOLS = [
    {
        "name": "create_improvement_pr",
        "description": "Open an improvement draft for the selected repository",
        "function": create_improvement_pr,
        "parameters": {
            "repo_owner": "GitHub repository owner",
            "repo_name": "GitHub repository name",
            "title": "Title of the improvement PR",
            "description": "Detailed description of the improvements",
            "files_changed": "Comma-separated list of files that were changed",
        },
    },
    {
        "name": "create_feature_pr",
        "description": "Open a feature draft for the selected repository",
        "function": create_feature_pr,
        "parameters": {
            "repo_owner": "GitHub repository owner",
            "repo_name": "GitHub repository name",
            "feature_name": "Name of the new feature",
            "description": "Description of what the feature does",
            "implementation_notes": "Additional implementation details (optional)",
            "files_modified": "Comma-separated list of files that were modified",
        },
    },
    {
        "name": "create_bugfix_pr",
        "description": "Open a bug fix draft for the selected repository",
        "function": create_bugfix_pr,
        "parameters": {
            "repo_owner": "GitHub repository owner",
            "repo_name": "GitHub repository name",
            "bug_description": "Description of the bug that was fixed",
            "fix_description": "Description of how the bug was fixed",
            "files_fixed": "Comma-separated list of files that were fixed",
        },
    },
    {
        "name": "get_repository_status",
        "description": "Get the current status of a GitHub repository",
        "function": get_repository_status,
        "parameters": {
            "repo_owner": "GitHub repository owner",
            "repo_name": "GitHub repository name",
        },
    },
    {
        "name": "commit_and_push_changes",
        "description": "Commit and push changes to the current branch of a repository",
        "function": commit_and_push_changes,
        "parameters": {
            "repo_owner": "GitHub repository owner",
            "repo_name": "GitHub repository name",
            "commit_message": "Commit message",
            "files_to_add": "Comma-separated list of all changed files to add",
        },
    },
    {
        "name": "create_and_switch_branch",
        "description": "Create a new branch and switch to it in a repository",
        "function": create_and_switch_branch,
        "parameters": {
            "repo_owner": "GitHub repository owner",
            "repo_name": "GitHub repository name",
            "branch_name": "Name of the new branch to create",
        },
    },
]
