"""Allowlisted child task outcomes for HTTP, WebSocket and Link replies."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from penguin.multi.outcomes import ChildExecutionOutcome, ParentAggregation

__all__ = ["project_child_result"]


def project_child_result(
    payload: dict[str, Any], result: Mapping[str, Any], *, link: bool = False
) -> dict[str, Any]:
    """Add a bounded result snapshot without exposing private child evidence.

    The root model's answer is still returned normally. Link receives references
    in place of tactical results, whose arguments often contain the assignment.
    The source result remains available for local diagnostics and evidence.
    """
    if "child_aggregation" not in result:
        return payload
    if link:
        payload["action_results"] = []
        payload.pop("reasoning", None)
        payload.pop("reasoning_note", None)
    aggregation = result.get("child_aggregation")
    children = aggregation.get("children") if isinstance(aggregation, Mapping) else None
    if not isinstance(children, list) or not children:
        return payload
    snapshot = ParentAggregation.collect(
        ChildExecutionOutcome.from_public(item) for item in children
    ).to_dict(public=True)
    payload["child_aggregation"] = snapshot
    if not snapshot["complete"] or result.get("partial") is True:
        payload["partial"] = True
        if result.get("finish_status") == "partial":
            payload["finish_status"] = "partial"
        if result.get("status") == "partial":
            payload["status"] = "partial"
    return payload
