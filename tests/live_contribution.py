"""Deliberately opt-in GitHub test target and independent read-back checks."""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx
import pytest


def live_target() -> tuple[str, str]:
    """Require separate affirmative consent and a designated test repository."""
    if os.environ.get("PENGUIN_LIVE_GITHUB") != "create-test-draft":
        pytest.skip("Creating a live test draft requires explicit opt-in")
    slug = os.environ["PENGUIN_GITHUB_TEST_REPOSITORY"].lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*/penguin-test-repo", slug):
        pytest.fail("Choose a designated penguin-test-repo")
    token = os.environ.get("PENGUIN_GITHUB_TEST_TOKEN")
    if not token:
        pytest.fail("A dedicated GitHub test token is required")
    return slug, token


def task_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    """Only accept a structured repository action result."""
    for action in payload.get("action_results", []):
        name = action.get("action") or action.get("action_name") or action.get("tool")
        if name != "create_improvement_pr":
            continue
        value = action.get("result", action.get("output"))
        if isinstance(value, str):
            value = json.loads(value)
        if isinstance(value, dict) and value.get("status") in {
            "created",
            "already_exists",
        }:
            return value
    pytest.fail("No structured contribution receipt was returned")


def verify_live_draft(slug: str, token: str, receipt: dict[str, Any]) -> None:
    """Check the destination and commit through an independent HTTP client."""
    assert receipt["repository"].lower() == slug
    number = receipt["pr_number"]
    assert type(number) is int and number > 0
    assert receipt["pr_url"].lower() == f"https://github.com/{slug}/pull/{number}"
    sha = receipt["commit_sha"]
    assert re.fullmatch("[a-f0-9]{40}", sha)
    with httpx.Client(
        base_url=f"https://api.github.com/repos/{slug}/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        destination = client.get("")
        destination.raise_for_status()
        draft = client.get(f"pulls/{number}")
        draft.raise_for_status()
    repo = destination.json()
    pr = draft.json()
    assert pr["draft"] is True and pr["state"] == "open"
    assert pr["head"]["repo"]["id"] == pr["base"]["repo"]["id"] == repo["id"]
    assert pr["head"]["sha"] == sha
    assert pr["head"]["ref"] == receipt["branch"]
    assert pr["head"]["ref"].startswith("penguin/task-")
    assert pr["base"]["ref"] == receipt["base"] == repo["default_branch"]
