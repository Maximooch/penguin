"""Gather streamed provider tool calls with one promotion rule.

A provider streams a tool call in pieces: a start with a name and id, argument
fragments, then an end. ``ToolCallAccumulator`` keeps calls that are still
streaming apart from calls that are complete. The rule every adapter follows:

- A call becomes pending (runnable) only when it is closed: its own end event
  arrived, or the whole stream ended cleanly and ``close_all`` was called.
- A pending call is merged with another only when they share a ``call_id`` or
  ``item_id``. Calls without ids are never merged, even when identical.
- A call without a name is never pending.
- ``discard`` drops everything, for a stream that failed.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Hashable
from typing import Any, Optional

__all__ = ["ToolCallAccumulator"]

_FIELDS = ("item_id", "call_id", "name", "arguments")


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject a key repeated at any depth, including escaped equivalents."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Repeated tool argument")
        result[key] = value
    return result


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite tool argument")
    return value


def _complete_arguments(raw: Any) -> str:
    """Verify that execution can read the same unambiguous JSON object."""
    try:
        if isinstance(raw, dict):
            raw = json.dumps(raw, separators=(",", ":"), allow_nan=False)
        if isinstance(raw, str):
            parsed = json.loads(
                raw,
                object_pairs_hook=_unique_keys,
                parse_constant=_finite_number,
                parse_float=_finite_number,
            )
            if isinstance(parsed, dict):
                return raw
    except (TypeError, ValueError, OverflowError, RecursionError):
        # A parser error can include the raw arguments. Use a fixed diagnostic.
        raise ValueError("Invalid JSON object in tool completion") from None
    raise ValueError("Tool completion requires JSON object arguments")


class ToolCallAccumulator:
    """Open (streaming) and pending (complete) tool calls for one request."""

    def __init__(
        self,
        *,
        on_call_ready: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self._open: dict[Hashable, dict[str, Any]] = {}
        self._pending: list[dict[str, Any]] = []
        self._on_call_ready = on_call_ready
        self._observed = False

    @property
    def observed(self) -> bool:
        """Whether any call began this attempt, even if later discarded."""
        return self._observed

    def begin_attempt(self) -> None:
        """Reset a request while preserving any registered eager read hook."""
        self.discard()
        self._observed = False

    def set_on_call_ready(
        self,
        callback: Optional[Callable[[dict[str, Any]], None]],
    ) -> None:
        """Attach or detach an eager callback fired when a streamed call closes."""
        self._on_call_ready = callback

    # --- streaming --------------------------------------------------------

    def open_call(
        self,
        key: Hashable,
        *,
        call_id: Any = None,
        item_id: Any = None,
        name: Any = None,
        arguments: Optional[str] = None,
    ) -> None:
        """Start a streamed call, or fill in fields of one already started."""
        self._observed = True
        call = self._open.setdefault(
            key, {"item_id": None, "call_id": None, "name": None, "arguments": ""}
        )
        for field, value in (("call_id", call_id), ("item_id", item_id)):
            if _text(value):
                call[field] = _text(value)
        if _text(name):
            call["name"] = _text(name)
        if isinstance(arguments, str) and arguments and not call["arguments"]:
            call["arguments"] = arguments

    def append_arguments(self, key: Hashable, delta: Any) -> None:
        """Append an argument fragment to a streamed call."""
        if not isinstance(delta, str) or not delta:
            return
        self.open_call(key)
        self._open[key]["arguments"] += delta

    def close_call(
        self,
        key: Hashable,
        *,
        arguments: Optional[str] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        """End a streamed call and make it pending.

        Args:
            key: The key the call was opened with.
            arguments: The provider's final arguments, replacing the streamed
                fragments when given.
            **fields: ``call_id``, ``item_id`` or ``name`` from the end event.

        Returns:
            The pending call, or ``None`` when it has no name.
        """
        self.open_call(key, **fields)
        call = self._open.pop(key)
        if isinstance(arguments, str):
            call["arguments"] = arguments
        return self.add(call)

    def close_completed_open_before(self, incoming_key: Hashable) -> list[dict[str, Any]]:
        """Eagerly close earlier open integer-indexed calls whose JSON args are complete.

        OpenAI-compatible chat-completions streams (e.g. OpenRouter) do not emit
        per-tool end events; they simply advance ``index`` (0 -> 1 -> 2). Closing
        prior indices once a higher index begins AND their arguments already parse
        as a complete JSON object unlocks genuine mid-stream eager dispatch without
        risking premature closure on interleaved fragments.
        """
        if not isinstance(incoming_key, int) or incoming_key in self._open:
            return []
        closed: list[dict[str, Any]] = []
        for key in list(self._open):
            if not isinstance(key, int) or key >= incoming_key:
                continue
            entry = self._open.get(key)
            if not entry or not _text(entry.get("name")):
                continue
            raw_args = str(entry.get("arguments") or "").strip()
            if not raw_args.startswith("{"):
                continue
            try:
                parsed = json.loads(raw_args)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            promoted = self.close_call(key)
            if promoted is not None:
                closed.append(promoted)
        return closed

    def close_all(self) -> None:
        """End every streamed call, in the order they were opened."""
        for key in list(self._open):
            self.close_call(key)

    # --- complete calls ---------------------------------------------------

    def add_complete_batch(self, calls: list[dict[str, Any]]) -> None:
        """Validate a whole completion before the first eager read can start.

        Unlike streaming fragments, each entry here must already contain its
        exact identity and complete arguments. A second occurrence of an ID
        cannot be interpreted as a continuation.
        """
        if not calls:
            return
        self._observed = True
        if self._open or self._pending:
            raise ValueError("Tool completion overlaps a previous group")
        validated: list[dict[str, str]] = []
        seen: set[str] = set()
        for call in calls:
            call_id = call.get("call_id")
            name = call.get("name")
            if (
                not isinstance(call_id, str)
                or not call_id
                or call_id != call_id.strip()
                or call_id in seen
                or not isinstance(name, str)
                or not name
                or name != name.strip()
            ):
                raise ValueError("Tool completion has a missing or ambiguous identity")
            seen.add(call_id)
            validated.append(
                {
                    "item_id": call_id,
                    "call_id": call_id,
                    "name": name,
                    "arguments": _complete_arguments(call.get("arguments")),
                }
            )
        for call in validated:
            self.add(call)

    def add(self, call: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Record a complete call, merging it with a pending call of the same id.

        Returns:
            The pending call, or ``None`` when it has no name.
        """
        self._observed = True
        incoming = {
            "item_id": _text(call.get("item_id")),
            "call_id": _text(call.get("call_id")),
            "name": _text(call.get("name")),
            "arguments": str(call.get("arguments") or ""),
        }
        for pending in self._pending:
            if any(
                incoming[field] and incoming[field] == pending[field]
                for field in ("call_id", "item_id")
            ):
                for field in _FIELDS:
                    if incoming[field]:
                        pending[field] = incoming[field]
                return pending
        if not incoming["name"]:
            return None
        self._pending.append(incoming)
        if self._on_call_ready is not None:
            self._on_call_ready(dict(incoming))
        return incoming

    # --- reading ----------------------------------------------------------

    def has_open(self) -> bool:
        """Return whether a call is still streaming."""
        return bool(self._open)

    def is_open(self, key: Hashable) -> bool:
        """Return whether the call opened with ``key`` is still streaming."""
        return key in self._open

    def open_keys(self) -> list[Hashable]:
        """Return the keys of calls still streaming, in the order opened."""
        return list(self._open)

    def has_pending(self) -> bool:
        """Return whether a complete call is waiting to run."""
        return bool(self._pending)

    @property
    def last(self) -> Optional[dict[str, Any]]:
        """The most recently recorded pending call."""
        return self._pending[-1] if self._pending else None

    def snapshot(self) -> list[dict[str, Any]]:
        """Copy pending tool calls for an explicit per-request result."""
        return [dict(call) for call in self._pending]

    def drain(self) -> list[dict[str, Any]]:
        """Return the pending calls as copies and clear all state."""
        calls = self.snapshot()
        self.discard()
        return calls

    def discard(self) -> None:
        """Drop open and pending calls."""
        self._open.clear()
        self._pending.clear()
