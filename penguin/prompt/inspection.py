"""Opt-in, local diagnostics at APIClient's provider handoff."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context

from .request import request_system_prompt

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.llm.contracts import LLMCallResult

__all__ = ["PromptInspection", "PromptObservation", "inspect_prompt_calls"]


@dataclass(frozen=True)
class PromptObservation:
    """Approximate input components and actual counts when supplied by the provider."""

    system_fingerprint: str | None
    system_characters: int
    system_estimated_tokens: int
    packet_messages: int
    packet_estimated_tokens: int | None
    tool_schemas: int
    tool_estimated_tokens: int | None
    streaming: bool
    outcome: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None


def _estimate(data: list[Any]) -> int | None:
    if not data:
        return 0
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
        size = sum(len(chunk.encode()) for chunk in encoder.iterencode(data))
        return (size + 3) // 4
    except (TypeError, ValueError, RecursionError):
        # Attachments and provider-native objects may not be JSON serializable.
        return None


def _count(usage: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = usage.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


class PromptInspection:
    """Keep the most recent 32 observations in memory and no transcript."""

    __slots__ = (
        "_client",
        "_include",
        "_owner",
        "_records",
        "_scope",
        "_task",
        "_text",
    )

    def __init__(self, client: Any, include_system_text: bool) -> None:
        self._client = client
        self._task = asyncio.current_task()
        self._owner = approval_owner()
        self._scope = get_current_execution_context()
        self._include = include_system_text
        self._text: str | None = None
        self._records: deque[PromptObservation] = deque(maxlen=32)

    def _active(self) -> bool:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return False
        return (
            _current.get() is self
            and self._task is not None
            and self._task is task
            and self._owner == approval_owner()
            and (self._scope is None or self._scope is get_current_execution_context())
        )

    def __getstate__(self) -> None:
        """Prevent exporting a live client reference or transient system text."""
        raise TypeError("Prompt inspections cannot be serialized")

    @property
    def observations(self) -> tuple[PromptObservation, ...]:
        """Return only sizes, a fingerprint, status and numeric usage."""
        return tuple(self._records)

    @property
    def latest_system_text(self) -> str | None:
        """Expose the exact injected system string only during an opted-in scope."""
        return self._text if self._active() and self._include else None

    def _close(self) -> None:
        self._text = None
        self._task = self._client = self._scope = self._owner = None


_current: ContextVar[PromptInspection | None] = ContextVar(
    "penguin_prompt_inspector", default=None
)


@contextmanager
def inspect_prompt_calls(
    client: Any, *, include_system_text: bool = False
) -> Iterator[PromptInspection]:
    """Observe this task's calls on one low-level APIClient without export or logs."""
    if client is None or type(include_system_text) is not bool:
        raise ValueError("Choose one client and an explicit Boolean capture mode")
    inspection = PromptInspection(client, include_system_text)
    token = _current.set(inspection)
    try:
        yield inspection
    finally:
        inspection._close()
        _current.reset(token)


class _Attempt:
    def __init__(self, inspection: PromptInspection, initial: PromptObservation):
        self.inspection = inspection
        self.initial = initial

    def finish(self, result: LLMCallResult) -> None:
        """Read allowlisted counters only, including on failed and cancelled calls."""
        if not self.inspection._active():
            return
        usage = result.usage if isinstance(result.usage, dict) else {}
        self.inspection._records.append(
            replace(
                self.initial,
                outcome=result.status.value,
                input_tokens=_count(usage, "input_tokens", "prompt_tokens"),
                output_tokens=_count(usage, "output_tokens", "completion_tokens"),
                cache_read_tokens=_count(
                    usage,
                    "cache_read_tokens",
                    "cache_read_input_tokens",
                    "cached_tokens",
                ),
            )
        )


def begin_observation(
    client: Any,
    messages: list[dict[str, Any]],
    tools: Any,
    *,
    streaming: bool,
) -> _Attempt | None:
    """Observe prepared inputs only for a matching, live inspection context."""
    inspector = _current.get()
    if inspector is None or inspector._client is not client or not inspector._active():
        return None
    prompt = request_system_prompt(client)
    # Other system-role rows can contain workspace content or tool results.
    # Match only the row injected by this client, never an arbitrary system row.
    injected = (
        isinstance(prompt, str)
        and bool(prompt)
        and bool(messages)
        and messages[0].get("role") == "system"
        and messages[0].get("content") == prompt
    )
    text = prompt if injected else ""
    inspector._text = text if injected and inspector._include else None
    raw = text.encode("utf-8", errors="replace")
    packet = messages[1:] if injected else messages
    schemas = tools if isinstance(tools, list) else []
    return _Attempt(
        inspector,
        PromptObservation(
            system_fingerprint=sha256(raw).hexdigest() if injected else None,
            system_characters=len(text),
            system_estimated_tokens=(len(raw) + 3) // 4,
            packet_messages=len(packet),
            packet_estimated_tokens=_estimate(packet),
            tool_schemas=len(schemas),
            tool_estimated_tokens=_estimate(schemas),
            streaming=bool(streaming),
        ),
    )
