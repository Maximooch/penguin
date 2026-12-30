"""Execute native and CodeAct tools and persist ordered results for an Engine turn."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from penguin.engine_runtime.state import _CURRENT_ENGINE_RUN_STATE
from penguin.llm.runtime import EagerReadDispatcher, execute_pending_tool_calls
from penguin.llm.tool_delivery import ToolDeliveries
from penguin.llm.tool_journal import ToolJournal
from penguin.system.state import MessageCategory
from penguin.tools.output_artifacts import artifact_directory
from penguin.tools.runtime import (
    DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS,
    ToolCall,
    ToolExecutionPolicy,
    ToolResult,
    execute_tool_calls_ordered,
    image_artifacts_from_action_result,
    legacy_action_result_from_tool_result,
    tool_call_with_schedule_metadata,
    tool_calls_from_codeact_actions,
)
from penguin.utils.parser import ActionExecutor, CodeActAction, parse_action

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.llm.api_client import APIClient
    from penguin.system.conversation_manager import ConversationManager

__all__ = ["ToolEngineFacade"]

logger = logging.getLogger("penguin.engine")


class ToolEngineFacade:
    """Coordinate tool execution, delivery and artifact tracking."""

    async def _handle_responses_tool_call(
        self,
        api_client: APIClient,
        tool_manager,
        cm: ConversationManager,
    ) -> dict[str, Any] | None:
        """Handle Responses API tool_call if one was triggered.

        Args:
            api_client: The API client (to get tool_call info from handler)
            tool_manager: Tool manager to execute the tool
            cm: Conversation manager to persist result

        Returns:
            Action result dict if tool was executed, None otherwise
        """
        results = await self._handle_responses_tool_calls(
            api_client,
            tool_manager,
            cm,
        )
        return results[0] if results else None

    def _resolve_tool_output_max_chars(self) -> int | None:
        """Resolve the per-tool model-visible output cap.

        Non-positive values (<= 0) disable truncation and expose full tool
        output to the model.
        """

        raw_value = os.environ.get("PENGUIN_TOOL_OUTPUT_MAX_CHARS")
        if raw_value is None:
            from penguin.core_runtime.elastic_cores import elastic_cores_enabled
            from penguin.tools.tool_profile import active_tool_profile

            if elastic_cores_enabled() or active_tool_profile() == "core":
                return min(DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS, 24_000)
            return DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS
        try:
            value = int(raw_value)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid PENGUIN_TOOL_OUTPUT_MAX_CHARS=%r; using default %s",
                raw_value,
                DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS,
            )
            return DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS
        if value <= 0:
            logger.info(
                "PENGUIN_TOOL_OUTPUT_MAX_CHARS=%s disables tool output truncation; "
                "full tool output will be model-visible",
                raw_value,
            )
            return None
        return value

    def _tool_output_artifact_dir(self, cm: ConversationManager) -> Path | None:
        """Return the workspace-local artifact directory for tool outputs."""

        try:
            session = (
                cm.get_current_session() if hasattr(cm, "get_current_session") else None
            )
            session_id = str(getattr(session, "id", "") or "unknown").strip()
            workspace_path = getattr(cm, "workspace_path", None)
            if workspace_path is None:
                return None
            return artifact_directory(workspace_path, session_id)
        except (OSError, TypeError, ValueError, RuntimeError):
            logger.debug(
                "Failed to resolve tool output artifact directory", exc_info=True
            )
            return None

    def _tool_execution_policy(
        self,
        cm: ConversationManager,
        *,
        max_calls: int | None = None,
        catch_exceptions: bool = False,
    ) -> ToolExecutionPolicy:
        """Build the conservative serial tool execution policy."""

        max_output_chars = self._resolve_tool_output_max_chars()
        return ToolExecutionPolicy(
            max_calls=max_calls,
            catch_exceptions=catch_exceptions,
            max_output_chars=max_output_chars,
            artifact_dir=(
                self._tool_output_artifact_dir(cm)
                if max_output_chars is not None
                else None
            ),
        )

    async def _handle_responses_tool_calls(
        self,
        api_client: APIClient,
        tool_manager,
        cm: ConversationManager,
        *,
        eager_dispatcher: EagerReadDispatcher | None = None,
    ) -> list[dict[str, Any]]:
        """Handle all pending Responses API tool calls.

        Args:
            api_client: The API client (to get tool_call info from handler)
            tool_manager: Tool manager to execute the tools
            cm: Conversation manager to persist results

        Returns:
            Action result dicts for executed tools.
        """

        # For tool-only turns (response_len == 0), persist a dedicated empty
        # assistant turn holder before add_action_result runs so tool_calls do
        # not mutate an earlier assistant message and bust the prompt KV cache.
        def prepare_turn() -> None:
            conv = getattr(cm, "conversation", None)
            session = getattr(conv, "session", None)
            msgs = getattr(session, "messages", None)
            if (
                isinstance(msgs, list)
                and callable(getattr(conv, "add_message", None))
                and (not msgs or getattr(msgs[-1], "role", None) != "assistant")
            ):
                conv.add_message(
                    role="assistant",
                    content="",
                    category=MessageCategory.DIALOG,
                    metadata={"tool_only_turn": True},
                )

        emit_elastic_event = None
        core_ref = getattr(cm, "core", None)
        if core_ref is not None and callable(getattr(core_ref, "emit_ui_event", None)):
            from penguin.system.execution_context import get_current_execution_context
            from penguin.system.runtime_events import wrap_opencode_event

            exec_ctx = get_current_execution_context()
            default_sid = (
                (exec_ctx.session_id or exec_ctx.conversation_id)
                if exec_ctx is not None
                else getattr(getattr(cm, "conversation", None), "session_id", None)
            )
            default_dir = exec_ctx.directory if exec_ctx is not None else None

            async def _emit_elastic(
                event_type: str, properties: dict[str, Any]
            ) -> None:
                await core_ref.emit_ui_event(
                    "opencode_event",
                    wrap_opencode_event(
                        event_type,
                        properties,
                        default_session_id=default_sid,
                        default_directory=default_dir,
                    ),
                )

            emit_elastic_event = _emit_elastic

        return await execute_pending_tool_calls(
            api_client=api_client,
            tool_manager=tool_manager,
            prepare_turn=prepare_turn,
            deliveries=ToolDeliveries.for_conversation(
                getattr(cm, "conversation", None)
            ),
            prefetched_calls=(
                eager_dispatcher.calls if eager_dispatcher is not None else None
            ),
            persist_tool_call_record=lambda tool_call: self._persist_tool_call_record(
                cm,
                tool_call,
            ),
            persist_tool_result_record=lambda tool_call, tool_result: (
                self._persist_tool_result_record(
                    cm,
                    tool_call,
                    tool_result,
                )
            ),
            execution_policy=self._tool_execution_policy(
                cm,
                catch_exceptions=True,
            ),
            persist_action_result=lambda action_result, tool_context: (
                cm.add_action_result(
                    action_type=action_result["action"],
                    result=action_result["result"],
                    status=action_result["status"],
                    tool_call_id=tool_context.get("tool_call_id"),
                    tool_arguments=tool_context.get("tool_arguments"),
                )
            ),
            emit_action_start=(
                (lambda payload: cm.core.emit_ui_event("action", payload))
                if hasattr(cm, "core") and cm.core
                else None
            ),
            emit_action_result=(
                (lambda payload: cm.core.emit_ui_event("action_result", payload))
                if hasattr(cm, "core") and cm.core
                else None
            ),
            emit_tool_timeline=lambda action_result: self._emit_tool_event(
                cm, action_result
            ),
            persist_image_artifacts=lambda action_result: (
                self._persist_tool_image_artifacts(cm, action_result)
            ),
            eager_prefetched=(
                eager_dispatcher.prefetched if eager_dispatcher is not None else None
            ),
            arbiter=(
                eager_dispatcher.arbiter if eager_dispatcher is not None else None
            ),
            emit_elastic_event=emit_elastic_event,
        )

    def _tool_journal(self, cm: ConversationManager) -> ToolJournal:
        state = _CURRENT_ENGINE_RUN_STATE.get()
        return ToolJournal(
            getattr(cm, "conversation", None),
            self._conversation_session(cm),
            recovery=state.provider_state.recovery if state else None,
        )

    def _persist_tool_call_record(
        self,
        cm: ConversationManager,
        tool_call: ToolCall,
    ) -> None:
        """Record a tool intent before dispatch."""
        self._tool_journal(cm).record_call(tool_call)

    def _persist_tool_result_record(
        self,
        cm: ConversationManager,
        tool_call: ToolCall,
        tool_result: ToolResult,
    ) -> None:
        """Record a tool outcome before the next provider step."""
        self._tool_journal(cm).record_result(tool_call, tool_result)

    def _persist_tool_image_artifacts(
        self, cm: ConversationManager, action_result: dict[str, Any]
    ) -> None:
        """Persist image artifacts from native tool results as visible images."""

        artifacts = image_artifacts_from_action_result(action_result)
        if not artifacts:
            return

        conversation = getattr(cm, "conversation", None)
        if conversation is None or not hasattr(conversation, "add_message"):
            return

        for artifact in artifacts:
            image_path = artifact.get("image_path")
            if not isinstance(image_path, str) or not image_path.strip():
                continue
            source_action = artifact.get("source_action") or action_result.get("action")
            content = [
                {
                    "type": "text",
                    "text": (
                        f"Image artifact from {source_action}: {image_path}. "
                        "Use this image for the next response."
                    ),
                },
                {"type": "image_url", "image_path": image_path},
            ]
            try:
                conversation.add_message(
                    "user",
                    content,
                    MessageCategory.SYSTEM_OUTPUT,
                    {
                        "type": "tool_image_artifact",
                        "action": source_action,
                        "filepath": image_path,
                    },
                    message_type="action",
                )
            except Exception as exc:
                logger.warning("Failed to persist tool image artifact: %s", exc)

    async def _emit_tool_event(
        self, cm: ConversationManager, action_result: dict[str, Any]
    ) -> None:
        """Emit UI event for tool execution result.

        Args:
            cm: Conversation manager (to access core for event emission)
            action_result: Dict with 'action', 'result', 'status' keys
        """
        if not hasattr(cm, "core") or not cm.core:
            return

        try:
            # Check config to see if tool results should be hidden
            from penguin.config import config

            hide_tool_results = False
            if isinstance(config, dict):
                cli_config = config.get("cli", {})
                display_config = cli_config.get("display", {})
                hide_tool_results = display_config.get("hide_tool_results", False)

            if hide_tool_results:
                return

            # Emit tool event for chronological timeline display
            await cm.core.emit_ui_event(
                "tool",
                {
                    "id": f"{action_result['action']}-{int(time.time() * 1000)}",
                    "phase": "end",
                    "action": action_result["action"],
                    "ts": int(time.time() * 1000),
                    "status": action_result.get("status", "completed"),
                    "result": str(action_result["result"])[
                        :200
                    ],  # Truncate for display
                },
            )
            await asyncio.sleep(0.01)  # Yield control to allow UI to render

        except Exception as e:
            logger.warning(f"Failed to emit tool result UI event: {e}")

    async def _execute_codeact_actions(
        self,
        cm: ConversationManager,
        action_executor: ActionExecutor,
        assistant_response: str,
    ) -> list[dict[str, Any]]:
        """Parse and execute CodeAct actions from assistant response.

        Args:
            cm: Conversation manager to persist results
            action_executor: Executor for actions
            assistant_response: Response text to parse for actions

        Returns:
            List of action result dicts with 'action', 'result', 'status' keys
        """
        action_results = []

        # WALLET_GUARD: Skip action parsing if model is echoing tool results
        if assistant_response and "[Tool Result]" in assistant_response:
            logger.warning(
                "[WALLET_GUARD] Skipping action parsing: response contains echoed "
                "'[Tool Result]' "
                f"(model confused about format, len={len(assistant_response)})"
            )
            return action_results

        actions: list[CodeActAction] = parse_action(assistant_response)
        tool_manager = getattr(action_executor, "tool_manager", None)
        metadata_getter = getattr(tool_manager, "get_tool_runtime_metadata", None)
        tool_calls = [
            tool_call_with_schedule_metadata(
                tool_call,
                metadata_getter(tool_call.name) if callable(metadata_getter) else None,
            )
            for tool_call in tool_calls_from_codeact_actions(actions)
        ]
        logger.debug(
            "[AUTO-CONTINUE FIX] Parsed %s actions from response", len(tool_calls)
        )
        if len(tool_calls) > 1:
            dropped_count = len(tool_calls) - 1
            logger.warning(
                "ActionXML response contained %s tool calls; executing the first "
                "and dropping %s because multi-call execution is disabled",
                len(tool_calls),
                dropped_count,
            )
            try:
                cm.conversation.add_message(
                    role="system",
                    content=(
                        "The previous assistant response included multiple "
                        "ActionXML tool calls. Penguin executed only the first "
                        "tool call because multi-call ActionXML execution is "
                        "disabled. Continue by issuing one complete tool call at "
                        "a time or explain the remaining work in plain text."
                    ),
                    category=MessageCategory.SYSTEM_OUTPUT,
                    metadata={
                        "type": "dropped_actionxml_calls",
                        "total_tool_calls": len(tool_calls),
                        "dropped_tool_calls": dropped_count,
                    },
                )
            except Exception:
                logger.debug(
                    "Failed to queue dropped ActionXML call note", exc_info=True
                )
        scheduled_tool_calls = tool_calls[:1]
        for tool_call in scheduled_tool_calls:
            self._persist_tool_call_record(cm, tool_call)

        async def _execute_actionxml_call(tool_call: Any) -> Any:
            return await action_executor.execute_action(tool_call.raw)

        scheduler_results = await execute_tool_calls_ordered(
            scheduled_tool_calls,
            _execute_actionxml_call,
            policy=self._tool_execution_policy(cm, max_calls=1),
        )

        for tool_call, tool_result in zip(scheduled_tool_calls, scheduler_results):
            self._persist_tool_result_record(cm, tool_call, tool_result)
            legacy_action_result = legacy_action_result_from_tool_result(tool_result)
            tool_arguments_text = (
                tool_call.arguments
                if isinstance(tool_call.arguments, str)
                else json.dumps(
                    tool_call.arguments,
                    default=str,
                    separators=(",", ":"),
                    sort_keys=True,
                )
            )
            runtime_action_result = {
                **(tool_result.structured_output or {}),
                **legacy_action_result,
                "tool_call_id": tool_call.id,
                "tool_arguments": tool_arguments_text,
                "output_hash": tool_result.output_hash,
            }
            action_results.append(runtime_action_result)

            # Persist result in conversation
            cm.add_action_result(
                action_type=legacy_action_result["action"],
                result=legacy_action_result["result"],
                status=legacy_action_result["status"],
                tool_call_id=tool_call.id,
                tool_arguments=runtime_action_result["tool_arguments"],
            )
            logger.debug(
                f"Added action result to conversation: {legacy_action_result['action']}"
            )

            # Emit UI event
            await self._emit_tool_event(cm, legacy_action_result)

            # NOTE: Removed hardcoded action_to_tool mapping (architectural violation)
            # ActionExecutor in parser.py handles CodeAct action → tool routing
            # Engine should not duplicate tool knowledge - see architecture.md

        return action_results
