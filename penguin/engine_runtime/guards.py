"""Bounded recovery and termination checks shared by response and task loops."""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from penguin.engine_runtime.context import _trace_log_info
from penguin.llm.tool_delivery import DELIVERY_STALL_NOTES
from penguin.system.state import MessageCategory
from penguin.tools.inspection_progress import allow_repeated_tool_use
from penguin.tools.runtime import tool_results_loop_identity
from penguin.utils.parser import ActionType, parse_action

if TYPE_CHECKING:
    from penguin.system.conversation_manager import ConversationManager

__all__ = ["GuardEngineFacade"]

logger = logging.getLogger("penguin.engine")


_ACTION_TAG_NAME_PATTERN = "|".join(action_type.value for action_type in ActionType)

_EMPTY_RESPONSE_PLACEHOLDER = "[Empty response from model]"
_TOOL_ONLY_STALL_NOTES = {
    **DELIVERY_STALL_NOTES,
    "process_wait_budget_exhausted": (
        "The process is still running but produced no new output within the "
        "waiting budget. Its process_id remains available for polling or stopping."
    ),
    "repeated_empty_tool_only_iterations": (
        "Stopping because empty tool-only turns repeated the same tool result "
        "identity; this is probably a stale loop rather than forward progress."
    ),
}

_VALID_TASK_FINISH_STATUSES = frozenset({"done", "partial", "blocked"})
_LEGACY_TASK_FINISH_STATUS_PATTERN = re.compile(
    r"\[FINISH_STATUS:(done|partial|blocked)\]\s*$"
)


class GuardEngineFacade:
    """Evaluate stop conditions and construct the next bounded recovery turn."""

    def _check_wallet_guard_termination(
        self,
        last_response: str,
        iteration_results: list[dict[str, Any]],
        mode: str = "response",
        *,
        codeact_enabled: bool = True,
    ) -> tuple[bool, str | None]:
        """Check WALLET_GUARD conditions that should terminate the loop.

        Both response and task loops use these termination checks.

        Args:
            last_response: The assistant's response text
            iteration_results: List of action results from this iteration
            mode: "response" or "task" for logging context

        Returns:
            Tuple of (should_break, completion_status)
            - should_break: True if loop should terminate
            - completion_status: None when the model answered and the run ends
              normally (the loop then uses its default status); otherwise why
              the guard stopped a run that was not making progress
        """
        if (last_response or "").strip() == _EMPTY_RESPONSE_PLACEHOLDER:
            last_response = ""
        stripped_response = (last_response or "").strip()
        loop_state = self._get_loop_state()

        identity = tool_results_loop_identity(iteration_results)
        loop_state.advise_inspection = loop_state.inspections.observe(identity)
        tool_only_break, tool_only_reason = loop_state.check_empty_tool_only(
            last_response,
            iteration_results,
            identity=identity,
        )
        if tool_only_break:
            logger.warning(
                "[WALLET_GUARD] Breaking %s: %s after %s consecutive empty "
                "tool-only iterations (repeated_signature=%s)",
                mode,
                tool_only_reason,
                loop_state.empty_tool_only_count,
                loop_state.repeated_tool_only_count,
            )
            return True, tool_only_reason

        # Check for no-action completion (models that don't use CodeAct format)
        if not iteration_results and last_response:
            if not codeact_enabled:
                return True, None
            has_action_tags = bool(
                re.search(r"<\w+>.*?</\w+>", last_response, re.DOTALL)
            )
            if not has_action_tags:
                logger.debug(
                    f"[WALLET_GUARD] No actions in {mode} response, treating as "
                    "complete (model may not support CodeAct)"
                )
                return True, None

        # Tool-only turns are valid for providers like OpenAI/Codex. Treat an
        # empty assistant transcript as in-progress work rather than a loop.
        if iteration_results and (
            not stripped_response or allow_repeated_tool_use(identity)
        ):
            loop_state.empty_response_count = 0
            loop_state.repeat_count = 0
            loop_state.last_response_hash = None
            return False, None

        # Check for confused model echoing tool results
        if last_response and "[Tool Result]" in last_response:
            logger.warning(
                f"[WALLET_GUARD] Breaking {mode}: model is echoing tool results as text"
            )
            return True, "tool_result_echo"

        # Check for repeated/looping responses
        if loop_state.check_repeated(last_response, identity.fingerprint):
            logger.warning(
                f"[WALLET_GUARD] Breaking {mode}: response repeated "
                f"{loop_state.repeat_count} times"
            )
            return True, "repeated_response"

        # Check for empty/trivial responses
        # Tool-bearing turns with assistant text still reset the trivial counter.
        if iteration_results:
            loop_state.empty_response_count = 0
            return False, None

        is_empty_or_trivial, should_break = loop_state.check_trivial(last_response)

        # DIAGNOSTIC: Log trivial responses
        if is_empty_or_trivial or len(last_response or "") < 20:
            last_action = (
                iteration_results[-1].get("action") if iteration_results else "none"
            )
            logger.warning(
                f"[WALLET_GUARD] Trivial response in {mode}: "
                f"raw={last_response!r}, "
                f"stripped_len={len(stripped_response)}, "
                f"last_action={last_action}, "
                f"iter={self.current_iteration}"
            )

        if is_empty_or_trivial:
            logger.debug(
                f"Empty/trivial response #{loop_state.empty_response_count} "
                f"({mode}): "
                f"'{stripped_response[:20] if stripped_response else '(empty)'}'"
            )

        if should_break:
            logger.warning(
                f"[WALLET_GUARD] Breaking {mode}: {loop_state.empty_response_count} "
                "consecutive trivial responses"
            )
            return True, "empty_responses"

        return False, None

    def _suppress_empty_tool_only_placeholder(
        self,
        cm: ConversationManager,
        assistant_response: str,
        iteration_results: list[dict[str, Any]],
    ) -> str:
        """Remove display-only empty placeholders before completion detection."""
        if assistant_response != _EMPTY_RESPONSE_PLACEHOLDER:
            return assistant_response

        try:
            conversation = getattr(cm, "conversation", None)
            session = getattr(conversation, "session", None)
            messages = getattr(session, "messages", None)
            last_message = (
                messages[-1] if isinstance(messages, list) and messages else None
            )
            if (
                last_message is not None
                and getattr(last_message, "role", None) == "assistant"
                and getattr(last_message, "content", None) == assistant_response
            ):
                messages.pop()
                if hasattr(conversation, "_modified"):
                    conversation._modified = True
                if getattr(conversation, "session_manager", None) and getattr(
                    session, "id", None
                ):
                    try:
                        conversation.session_manager.mark_session_modified(session.id)
                    except Exception:
                        logger.debug(
                            "Failed to mark session modified after suppressing "
                            "empty tool-only placeholder",
                            exc_info=True,
                        )
                logger.info(
                    "Suppressed generic empty-response placeholder for valid "
                    "tool-only turn"
                )
        except Exception:
            logger.debug(
                "Failed to suppress empty tool-only placeholder",
                exc_info=True,
            )
        return ""

    def _build_tool_only_stall_note(self, status: str | None) -> str:
        """Return a user-facing explanation for stalled tool-only loops."""
        if not isinstance(status, str):
            return ""
        note = _TOOL_ONLY_STALL_NOTES.get(status, "")
        if not note:
            return ""
        if status in DELIVERY_STALL_NOTES:
            return note

        loop_state = self._get_loop_state()
        repeated_tool = loop_state.last_tool_only_summary.strip()
        if repeated_tool:
            note = f"{note} Repeated tool result: {repeated_tool}."
        return f"{note} Automatic recovery did not produce forward progress."

    async def _record_tool_only_stall_note(
        self,
        cm: ConversationManager,
        status: str | None,
    ) -> str:
        """Persist a clearer terminal note for stalled tool-only loops."""
        note = self._build_tool_only_stall_note(status)
        if not note:
            return ""

        try:
            session_messages = (
                cm.conversation.session.messages
                if hasattr(cm.conversation, "session")
                else []
            )
            last_msg = session_messages[-1] if session_messages else None
            already_added = (
                last_msg
                and getattr(last_msg, "role", None) == "assistant"
                and getattr(last_msg, "content", None) == note
            )
        except Exception:
            already_added = False

        if not already_added:
            cm.conversation.add_assistant_message(note)
            await self._save_conversation(cm, async_save=True)
        return note

    def _queue_stall_recovery(self, cm: Any, status: str | None) -> bool:
        """Offer one corrective turn; never replay the stalled tool automatically."""
        state = self._get_loop_state()
        if status in DELIVERY_STALL_NOTES and status != "tool_delivery_completed":
            return False
        if status not in _TOOL_ONLY_STALL_NOTES or state.stall_recovery_attempted:
            return False
        cm.conversation.add_message(
            role="system",
            content=(
                "The same tool result has repeated without progress. Continue the "
                "authorized task using the retained results; choose a different next "
                "step or explain a concrete blocker. Do not ask the user to resume. "
                "Tool execution status is not process lifecycle status. For an exited "
                "process consume its exit code and retained output; for a running "
                "process use its existing process_id. Do not restart commands or "
                "replay mutations without checking whether they already ran. "
                f"Repeated result: {state.last_tool_only_summary}"
            ),
            category=MessageCategory.SYSTEM_OUTPUT,
            metadata={"type": "tool_loop_recovery", "reason": status},
        )
        state.stall_recovery_attempted = True
        return True

    def _looks_like_malformed_action_output(self, response: str) -> bool:
        """Return whether text looks like a partial or malformed tool call."""
        if not isinstance(response, str) or not response.strip():
            return False
        if parse_action(response):
            return False

        stripped = response.strip()
        if re.search(rf"</(?:{_ACTION_TAG_NAME_PATTERN})>", stripped, re.IGNORECASE):
            return True
        if re.search(
            rf"<(?:{_ACTION_TAG_NAME_PATTERN})>(?:(?!</).)*$",
            stripped,
            re.DOTALL | re.IGNORECASE,
        ):
            return True
        if re.search(
            rf"<(?:{_ACTION_TAG_NAME_PATTERN})?[^>]*$", stripped, re.IGNORECASE
        ):
            return True
        return False

    def _queue_malformed_action_repair_note(
        self,
        cm: Any,
        response: str,
        *,
        mode: str,
    ) -> None:
        """Ask the model to repair the broken tool syntax in ``response``."""
        request_id, session_id = self._trace_request_fields()
        preview = self._trace_preview(response)
        logger.warning(
            "[WALLET_GUARD] Malformed action syntax in %s response request=%s "
            "session=%s preview=%r",
            mode,
            request_id,
            session_id or "unknown",
            preview,
        )
        try:
            cm.conversation.add_message(
                role="system",
                content=(
                    "The previous assistant response ended with malformed or "
                    "partial tool syntax. "
                    "Do not treat it as complete. Repair by continuing with either "
                    "plain assistant text "
                    "or one complete valid tool tag. Do not emit dangling XML-like "
                    "fragments."
                ),
                category=MessageCategory.SYSTEM_OUTPUT,
                metadata={
                    "type": "malformed_action_output",
                    "mode": mode,
                    "preview": preview,
                },
                message_type="status",
            )
        except Exception:
            logger.exception("Failed to record malformed action repair note")
            return

        _trace_log_info(
            "engine.action.repair request=%s session=%s mode=%s conv_session=%s "
            "preview=%r",
            request_id,
            session_id or "unknown",
            mode,
            self._conversation_session_id(cm) or "unknown",
            preview,
        )

    def _check_termination_signal(
        self,
        iteration_results: list[dict[str, Any]],
        termination_action: str,
    ) -> tuple[bool, str | None, str | None]:
        """Check if termination signal was received in iteration results.

        Args:
            iteration_results: Action results from current iteration
            termination_action: Action name that signals termination

        Returns:
            Tuple of (signal_detected, finish_status, finish_summary).
        """
        for result in iteration_results:
            if not isinstance(result, dict):
                continue

            action_name = result.get("action", "")
            is_termination_action = action_name == termination_action or (
                termination_action == "finish_task" and action_name == "task_completed"
            )
            if not is_termination_action or result.get("status") != "completed":
                continue

            if termination_action != "finish_task":
                return True, None, None

            arguments = result.get("tool_arguments")
            payload: dict[str, Any] | None = None
            legacy_summary: str | None = None
            if isinstance(arguments, dict):
                payload = arguments
            elif isinstance(arguments, str) and arguments.strip():
                try:
                    parsed = json.loads(arguments)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    payload = parsed
                elif (
                    action_name == "task_completed"
                    and not arguments.lstrip().startswith(("{", "["))
                ):
                    legacy_summary = arguments.strip()

            summary = legacy_summary
            if payload is not None:
                raw_summary = payload.get("summary")
                if isinstance(raw_summary, str) and raw_summary.strip():
                    summary = raw_summary.strip()

                raw_status = payload.get("status")
                if isinstance(raw_status, str):
                    normalized_status = raw_status.strip().lower()
                    if normalized_status in _VALID_TASK_FINISH_STATUSES:
                        return True, normalized_status, summary

            result_output = result.get("result", "")
            if action_name == "task_completed" and isinstance(result_output, str):
                legacy_match = _LEGACY_TASK_FINISH_STATUS_PATTERN.search(result_output)
                if legacy_match:
                    return True, legacy_match.group(1), summary

        return False, None, None

    async def _check_stop(self) -> bool:
        for cond in self.stop_conditions:
            if await cond.should_stop(self):
                logger.info("Engine stopping due to %s", cond.__class__.__name__)
                return True
        return False
