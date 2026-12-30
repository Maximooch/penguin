"""Collect OpenRouter reasoning blocks and replay them on matching tool turns."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .contracts import LLMCallResult, stable_payload_hash

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["OpenRouterReplay", "ReasoningDetails"]


@dataclass
class ReasoningDetails:
    """Reassemble interleaved text, summary and encrypted blocks by index."""

    _blocks: dict[int, dict[str, Any]] = field(default_factory=dict, repr=False)

    def add(self, fragments: Any) -> None:
        """Concatenate split fields while preserving opaque provider metadata."""
        if not isinstance(fragments, list):
            return
        for fragment in fragments:
            if not isinstance(fragment, dict):
                continue
            index = fragment.get("index", len(self._blocks))
            if not isinstance(index, int) or index < 0:
                continue
            block = self._blocks.setdefault(index, {})
            for key, value in fragment.items():
                if value is None:
                    continue
                if key in {"text", "summary", "data", "signature"} and isinstance(
                    value, str
                ):
                    block[key] = str(block.get(key, "")) + value
                else:
                    block[key] = value

    def ordered(self) -> list[dict[str, Any]]:
        """Return isolated copies in provider order."""
        return [deepcopy(self._blocks[key]) for key in sorted(self._blocks)]


def _turn_key(calls: Any) -> str | None:
    """Match the entire original call group, including arguments and order."""
    if not isinstance(calls, list) or not calls:
        return None
    signatures = []
    ids = set()
    for call in calls:
        if not isinstance(call, dict):
            return None
        function = call.get("function", call)
        if not isinstance(function, dict):
            return None
        call_id = call.get("id") or call.get("call_id")
        name = function.get("name")
        if not isinstance(call_id, str) or not call_id or call_id in ids or not name:
            return None
        ids.add(call_id)
        signatures.append((call_id, name, function.get("arguments") or "{}"))
    return stable_payload_hash(signatures)


@dataclass
class OpenRouterReplay:
    """Keep opaque details in memory for a single engine run, model and client.

    Tool messages are rebuilt from history each iteration. Overlay the details
    only on the exact assistant group followed by its results. Trimming, editing
    or dropping that turn retires its details without modifying stored history.
    """

    client: Any = field(repr=False)
    _turns: dict[str, list[dict[str, Any]]] = field(default_factory=dict, repr=False)

    def record(self, result: LLMCallResult | None) -> None:
        """Remember only complete successful native tool turns."""
        if not isinstance(result, LLMCallResult) or not result.succeeded:
            return
        details = result.provider_data.get("reasoning_details")
        key = _turn_key(result.tool_calls)
        if key and isinstance(details, list) and details:
            self._turns[key] = deepcopy(details)

    def prepare(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return an overlaid request without mutating caller-owned messages."""
        if not self._turns:
            return messages
        outgoing = list(messages)
        retained = {}
        for index, message in enumerate(messages):
            if message.get("role") != "assistant":
                continue
            calls = message.get("tool_calls")
            key = _turn_key(calls)
            if not key or key not in self._turns:
                continue
            expected = {str(call.get("id") or "") for call in calls}
            results = messages[index + 1 : index + 1 + len(calls)]
            if len(results) != len(calls) or any(
                row.get("role") != "tool" for row in results
            ):
                continue
            if expected != {str(row.get("tool_call_id") or "") for row in results}:
                continue
            retained[key] = self._turns[key]
            outgoing[index] = {
                **message,
                "reasoning_details": deepcopy(self._turns[key]),
            }
        self._turns = retained
        return outgoing

    def token_overhead(self, calls: Any, count: Callable[[Any], int]) -> int:
        """Charge opaque details to their own call group without releasing it."""
        key = _turn_key(calls)
        if not key or key not in self._turns:
            return 0
        return count(
            json.dumps({"reasoning_details": self._turns[key]}, ensure_ascii=False)
        )
