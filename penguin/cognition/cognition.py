"""Compatibility response parsing for the original public CognitionSystem API."""

from __future__ import annotations

import inspect
import logging
import warnings
from typing import TYPE_CHECKING, Any

from penguin.llm.contracts import FinishReason, LLMCallResult

if TYPE_CHECKING:
    from penguin.utils.parser import CodeActAction

__all__ = ["CognitionSystem", "ResponseProcessor"]

logger = logging.getLogger(__name__)


class ResponseProcessor:
    """Normalize assistant text without turning error metadata into actions."""

    async def process_response(
        self, raw_response: Any, *, parse_actions: bool = True
    ) -> tuple[str, list[CodeActAction]]:
        """Accept completed calls, legacy text envelopes and SDK choices."""
        if isinstance(raw_response, LLMCallResult):
            if (
                not raw_response.succeeded
                or raw_response.error is not None
                or raw_response.tool_calls
                or raw_response.pending_tool_call
                or raw_response.tool_call_started
                or raw_response.finish_reason
                not in {FinishReason.STOP, FinishReason.UNKNOWN}
            ):
                raise ValueError("This response requires Engine handling.")
            text = raw_response.text
        elif isinstance(raw_response, dict):
            if raw_response.get("error") or raw_response.get("tool_calls"):
                raise ValueError("The legacy client reported a failure.")
            text = raw_response.get("assistant_response")
        elif isinstance(raw_response, str):
            text = raw_response
        elif getattr(raw_response, "choices", None):
            choice = raw_response.choices[0]
            if (
                getattr(choice, "finish_reason", None) not in {None, "stop"}
                or getattr(choice.message, "tool_calls", None)
                or getattr(choice.message, "function_call", None)
            ):
                raise ValueError("This response requires Engine handling.")
            text = choice.message.content
        else:
            raise TypeError("Unsupported response type.")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("The response did not contain assistant text.")
        if not parse_actions:
            return text, []
        from penguin.utils.parser import parse_action

        return text, parse_action(text)


class CognitionSystem:
    """Legacy non-executing response helper. Use Penguin's client for new code."""

    def __init__(self, api_client: Any, diagnostics: Any) -> None:
        warnings.warn(
            "CognitionSystem is deprecated. Use penguin.PenguinClient.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.api_client = api_client
        self.diagnostics = diagnostics
        self.processor = ResponseProcessor()

    async def _request(self, messages: list[dict[str, Any]]) -> Any:
        if not messages:
            raise ValueError("A conversation must contain messages.")
        client = self.api_client
        result_method = getattr(client, "get_response_result", None)
        if callable(result_method):
            response = result_method(messages=messages, stream=False)
        else:
            content = messages[-1].get("content")
            vision = isinstance(content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url"
                for part in content
            )
            response = client.create_message(
                messages=messages,
                max_output_tokens=None,
                temperature=None,
                vision=vision,
            )
        return await response if inspect.isawaitable(response) else response

    async def get_response(
        self,
        conversation_history: list[dict[str, Any]],
        current_iteration: int | None = None,
        max_iterations: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Return the legacy result and stop flag. Never execute parsed actions."""
        try:
            raw = await self._request(conversation_history)
            model = getattr(self.api_client, "model_config", None)
            text, actions = await self.processor.process_response(
                raw, parse_actions=not getattr(model, "native_tools", False)
            )
        except Exception as error:
            logger.warning("Legacy response failed (%s)", type(error).__name__)
            return {
                "error": "Cognitive processing error",
                "assistant_response": "I could not process this request.",
                "actions": [],
            }, False

        if self.diagnostics is not None:
            try:
                self.diagnostics.update_tokens("main_model", "", text)
            except Exception as error:
                logger.warning("Token diagnostics failed (%s)", type(error).__name__)
        completed = any(
            action.action_type.value
            in {"finish_response", "finish_task", "task_completed"}
            for action in actions
        )
        return {
            "assistant_response": text,
            "actions": actions,
            "metadata": {
                "iteration": current_iteration,
                "max_iterations": max_iterations,
            },
        }, completed
