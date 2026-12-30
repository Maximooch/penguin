"""Persist tool records before and after execution on the owning session."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.tools.runtime import (
    tool_call_record_from_tool_call,
    tool_result_record_from_tool_result,
)

if TYPE_CHECKING:
    from penguin.tools.runtime import ToolCall, ToolResult

    from .background_task import BackgroundTask

__all__ = ["ToolJournal"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, repr=False)
class ToolJournal:
    """Keep background checkpoints strict while preserving ordinary session writes."""

    conversation: Any
    session: Any
    recovery: BackgroundTask | None = None

    def checkpoint(self, response_id: str) -> None:
        """Save the retrieval handle before the first background poll."""
        self.session.metadata["openai_background_id"] = response_id
        self.conversation._openai_background_id = response_id
        self._save("OpenAI response")

    def _save(self, operation: str) -> None:
        if not self.conversation.session_manager.save_session(self.session):
            raise RuntimeError(f"Could not checkpoint {operation}")

    def record_call(self, call: ToolCall) -> None:
        """Journal an effect before dispatch. A previous intent blocks resubmission."""
        self._record(call, None)

    def record_result(self, call: ToolCall, result: ToolResult) -> None:
        """Journal the completed outcome before the next provider request."""
        self._record(call, result)

    def _record(self, call: ToolCall, result: ToolResult | None) -> None:
        durable = isinstance(
            getattr(self.conversation, "_openai_background_id", None), str
        )
        if self.recovery is not None:
            self.recovery.journal(self.session, call, result)
        try:
            if result is None:
                if durable and any(
                    record.get("call_id") == call.id
                    for record in self.session.tool_call_records
                ):
                    raise RuntimeError(
                        f"Refusing to repeat background tool call {call.id}"
                    )
                add = getattr(self.session, "add_tool_call_record", None)
                if durable or callable(add):
                    add(tool_call_record_from_tool_call(call))
                if durable:
                    self._save("background tool before execution")
            else:
                add = getattr(self.session, "add_tool_result_record", None)
                if durable or callable(add):
                    add(tool_result_record_from_tool_result(result, tool_call=call))
                if durable:
                    self._save("background tool result")
        except Exception:
            if durable:
                raise
            logger.warning("Failed to persist tool record", exc_info=True)
