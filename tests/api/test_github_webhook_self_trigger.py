"""Penguin does not answer comments written by a bot, including its own (SM-11)."""

from __future__ import annotations

from typing import Any

import pytest

from penguin.web.integrations import github_webhook


def _payload(user: dict[str, Any], body: str) -> dict[str, Any]:
    return {
        "action": "created",
        "comment": {"body": body, "user": user, "id": 11},
        "issue": {"number": 7, "pull_request": {}},
        "repository": {"full_name": "owner/repo", "id": 31},
        "sender": user,
    }


@pytest.fixture(autouse=True)
def configure_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.delenv("GITHUB_APP_INSTALLATION_ID", raising=False)
    monkeypatch.delenv("PENGUIN_GITHUB_REPOSITORY_ID", raising=False)


OWN_COMMENT = (
    "✅ **Review complete!**\n\nLooks fine.\n\n---\n"
    "*💡 You can ask follow-up questions like: `@Penguin explain the security "
    "concern` or `@Penguin how would you fix line 407?`*"
)


@pytest.mark.parametrize(
    "user",
    [
        {"login": "penguin-agent[bot]", "type": "Bot"},
        {"login": "some-app[bot]", "type": "User"},
        {"login": "dependabot", "type": "Bot"},
    ],
)
def test_bot_comments_are_ignored(user: dict[str, Any]) -> None:
    assert (
        github_webhook.parse_delivery("issue_comment", _payload(user, OWN_COMMENT))
        is None
    )
    assert (
        github_webhook.parse_delivery("issue_comment", _payload(user, "@Penguin fix"))
        is None
    )


def test_human_mentions_are_still_handled() -> None:
    user = {"login": "maintainer", "type": "User", "id": 9}
    job = github_webhook.parse_delivery(
        "issue_comment", _payload(user, "@Penguin review")
    )
    assert job is not None and job.command == "review"
