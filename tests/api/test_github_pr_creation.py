"""Opt-in draft creation against a configured test server and GitHub repository."""

from __future__ import annotations

import os
from uuid import uuid4

import httpx
import pytest

from tests.live_contribution import live_target, task_receipt, verify_live_draft

pytestmark = [pytest.mark.e2e, pytest.mark.live]


def test_create_pr_via_task_endpoint() -> None:
    """Require a structured action receipt and independently confirm the draft."""
    slug, token = live_target()
    url = os.environ["PENGUIN_GITHUB_TEST_SERVER"].rstrip("/")
    parsed = httpx.URL(url)
    assert parsed.host in {"127.0.0.1", "::1", "localhost"}
    assert parsed.scheme in {"http", "https"} and not parsed.userinfo
    marker = uuid4().hex
    path = f"penguin-smoke-{marker}.md"
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=330) as client:
        result = client.post(
            url + "/api/v1/tasks/execute-sync",
            json={
                "name": "Create a Penguin test draft",
                "description": (
                    f"Use the prepared {slug} checkout. Create only {path} with "
                    f"the text '{marker}'. Use create_improvement_pr for that file. "
                    "Keep the draft open for human review. Do not merge or deploy."
                ),
                "continuous": False,
                "time_limit": 300,
            },
        )
        result.raise_for_status()
    verify_live_draft(slug, token, task_receipt(result.json()))
