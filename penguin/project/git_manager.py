"""Coordinate validated task publication with an explicit execution scope."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from penguin.config import GITHUB_REPOSITORY, get_api_key

from .contribution import UnknownOutcome, publish_task, task_branch
from .contribution_git import CheckedOutRepository, ContributionError, hosted_execution
from .contribution_remote import GitHubRemote, current_contribution
from .git_integration import GitIntegration

if TYPE_CHECKING:
    from github import Github

    from .manager import ProjectManager

__all__ = ["GitManager"]

logger = logging.getLogger(__name__)


def _get_github_app_client(
    app_id: str, private_key_path: str, installation_id: str
) -> Github | None:
    """Use an installation credential only on the trusted local host."""
    if hosted_execution():
        return None
    try:
        from github import Auth, Github

        key = Path(private_key_path).read_text(encoding="utf-8")
        auth = Auth.AppAuth(app_id, key).get_installation_auth(int(installation_id))
        return Github(auth=auth, retry=0, timeout=30)
    except Exception as exc:
        logger.warning("GitHub App setup failed (%s)", type(exc).__name__)
        return None


class GitManager:
    """Prepare a separate branch and report only independently verified PRs."""

    def __init__(
        self,
        workspace_path: str | Path,
        project_manager: ProjectManager | None = None,
        repo_owner_and_name: str | None = None,
    ) -> None:
        self.workspace_path = Path(workspace_path).resolve()
        self.project_manager = project_manager
        self.repo_owner_and_name = repo_owner_and_name or GITHUB_REPOSITORY
        self.git_integration = GitIntegration(
            self.workspace_path, self.repo_owner_and_name
        )
        self.github: Github | None = None

    def _initialize_github_client(self) -> Github | None:
        """Defer credential access until checkout identity has been checked."""
        if hosted_execution():
            return None
        if self.github is not None:
            return self.github
        app = get_api_key("GITHUB_APP_ID")
        key = get_api_key("GITHUB_APP_PRIVATE_KEY_PATH")
        install = get_api_key("GITHUB_APP_INSTALLATION_ID")
        if app or key or install:
            if not (app and key and install):
                raise ContributionError("Incomplete GitHub App configuration")
            return _get_github_app_client(app, key, install)
        token = get_api_key("GITHUB_TOKEN")
        if token:
            from github import Auth, Github

            return Github(auth=Auth.Token(token), retry=0, timeout=30)
        return None

    def _create_branch_name(self, task: Any) -> str:
        binding = current_contribution()
        return task_branch(task, binding.grant.contribution_id if binding else "")

    def _publish(
        self, task: Any, validation: dict[str, Any], cancelled: Event
    ) -> dict[str, Any]:
        if not self.repo_owner_and_name:
            raise ContributionError("Select a GitHub repository for this task")
        checkout = CheckedOutRepository(self.workspace_path, self.repo_owner_and_name)
        if cancelled.is_set():
            raise ContributionError("Publication was cancelled")
        client = None if hosted_execution() else self._initialize_github_client()
        try:
            remote = GitHubRemote(checkout, client, cancelled)
            return publish_task(remote, task, validation)
        finally:
            if client is not None and client is not self.github:
                client.close()

    async def create_pr_for_task(
        self, task: Any, validation_results: dict[str, Any]
    ) -> dict[str, Any]:
        """Publish one draft or reconcile a previously prepared contribution."""
        cancelled = Event()
        try:
            return await asyncio.to_thread(
                self.publish_validated, task, validation_results, cancelled
            )
        except asyncio.CancelledError:
            # A running write may have succeeded. Stop at the next boundary.
            cancelled.set()
            raise

    def publish_validated(
        self,
        task: Any,
        validation_results: dict[str, Any],
        cancelled: Event | None = None,
    ) -> dict[str, Any]:
        """Synchronous publication boundary for tool worker threads."""
        if (
            validation_results.get("validated") is not True
            or validation_results.get("acceptance_criteria_gate_passed", True)
            is not True
        ):
            return {"status": "validation_failed", "message": "Validation did not pass"}
        try:
            return self._publish(task, validation_results, cancelled or Event())
        except UnknownOutcome as exc:
            return {"status": "outcome_unknown", "message": str(exc)}
        except ContributionError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception as exc:
            # API errors can contain raw response bodies, headers and remote URLs.
            logger.warning("Contribution verification failed (%s)", type(exc).__name__)
            return {"status": "error", "message": "Could not verify the contribution"}
