"""Provider attempt accounting, failure handling and stream ownership."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.stream_cleanup import stop_producer
from penguin.core_runtime.stream_scope import StreamScope, resolve_stream_scope
from penguin.engine_runtime.context import _trace_log_info
from penguin.engine_runtime.state import _CURRENT_ENGINE_RUN_STATE
from penguin.llm.contracts import LLMProviderError
from penguin.llm.provider_events import (
    emit_provider_event,
    failure_result,
    retry_properties,
)
from penguin.llm.retry import ProviderRetryPolicy, RetryNotice
from penguin.llm.runtime import (
    build_empty_response_diagnostics as build_llm_empty_response_diagnostics,
    build_reasoning_fallback_note,
    call_with_retry as call_llm_with_retry,
    handler_has_pending_tool_call,
)
from penguin.system.context_packet import prepare_context_packet
from penguin.system.execution_context import get_current_execution_context
from penguin.utils.errors import LLMEmptyResponseError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from penguin.llm.api_client import APIClient
    from penguin.system.conversation_manager import ConversationManager

__all__ = ["ProviderEngineFacade"]

logger = logging.getLogger("penguin.engine")


_USAGE_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)


def _accumulate_usage(
    cumulative: dict[str, Any],
    current: Any,
) -> dict[str, Any]:
    """Return normalized billed usage accumulated across provider turns."""
    if not isinstance(current, dict) or not current:
        return cumulative

    updated = dict(cumulative)
    for key in _USAGE_TOKEN_FIELDS:
        value = current.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        updated[key] = int(updated.get(key, 0) or 0) + max(int(value), 0)

    total_tokens = current.get("total_tokens")
    if isinstance(total_tokens, bool) or not isinstance(total_tokens, (int, float)):
        total_tokens = sum(
            max(int(current.get(key, 0) or 0), 0)
            for key in ("input_tokens", "output_tokens", "reasoning_tokens")
            if isinstance(current.get(key), (int, float))
            and not isinstance(current.get(key), bool)
        )
    updated["total_tokens"] = int(updated.get("total_tokens", 0) or 0) + max(
        int(total_tokens),
        0,
    )

    cost = current.get("cost")
    if not isinstance(cost, bool) and isinstance(cost, (int, float)):
        updated["cost"] = float(updated.get("cost", 0.0) or 0.0) + max(
            float(cost),
            0.0,
        )
    return updated


class ProviderEngineFacade:
    """Run a provider call with its usage, lifecycle and response stream."""

    def _extract_usage_from_api_client(self, api_client: Any) -> dict[str, Any]:
        """Read normalized usage metadata from the active API client handler."""
        handler = getattr(api_client, "client_handler", None)
        getter = getattr(handler, "get_last_usage", None)
        if not callable(getter):
            return {}
        try:
            usage = getter()
        except Exception:
            return {}
        return usage if isinstance(usage, dict) else {}

    def _reset_provider_attempt_usage(self) -> None:
        """Reset request-local provider usage before a logical LLM step."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get() or self._default_run_state
        run_state.provider_attempt_usage = {}

    def _record_provider_attempt_usage(self, usage: dict[str, Any]) -> None:
        """Accumulate one provider request's normalized billed usage."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get() or self._default_run_state
        run_state.provider_attempt_usage = _accumulate_usage(
            getattr(run_state, "provider_attempt_usage", {}),
            usage,
        )

    def _consume_provider_attempt_usage(self, api_client: Any = None) -> dict[str, Any]:
        """Count a separate summary once, even if one of the requests failed."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get() or self._default_run_state
        usage = dict(getattr(run_state, "provider_attempt_usage", {}))
        if not usage and api_client is not None:
            usage = self._extract_usage_from_api_client(api_client)
        usage = _accumulate_usage(usage, getattr(run_state, "summary_usage", {}))
        run_state.summary_usage = {}
        run_state.provider_attempt_usage = {}
        return usage

    def _build_empty_response_diagnostics(
        self,
        api_client: APIClient,
        messages: list[dict[str, Any]],
        raw_response: str | None,
    ) -> dict[str, Any]:
        """Build detailed diagnostics for empty response errors.

        Args:
            api_client: The API client used
            messages: The messages sent to the API
            raw_response: The raw response (may be empty string, whitespace, or None)

        Returns:
            Dict with 'summary', 'user_message', and detailed diagnostic fields
        """
        provider_error = None
        try:
            error_getter = getattr(api_client, "get_last_error", None)
            provider_error = error_getter() if callable(error_getter) else None
        except Exception:
            provider_error = None

        return build_llm_empty_response_diagnostics(
            messages=messages,
            raw_response=raw_response,
            model_config=getattr(self, "model_config", None),
            provider_error=provider_error,
            handler=getattr(api_client, "client_handler", None),
        )

    def _handler_has_pending_tool_call(self, api_client: APIClient) -> bool:
        """Return whether the active handler captured a tool call to execute."""
        try:
            return handler_has_pending_tool_call(api_client)
        except Exception:
            logger.debug("Failed to check handler for pending tool call", exc_info=True)
            return False

    async def _provider_failure(
        self, cm: ConversationManager, exc: LLMProviderError | LLMEmptyResponseError
    ) -> dict[str, Any]:
        """Report a failed turn separately from the assistant transcript."""
        failure = failure_result(exc)
        error = failure["error"]
        logger.warning(
            "Provider failure category=%s diagnostic_id=%s recoverable=%s",
            error["category"],
            error["diagnostic_id"],
            failure["recoverable"],
        )
        await emit_provider_event(
            getattr(cm, "core", None),
            "provider.error",
            {**error, "recoverable": failure["recoverable"]},
            session_id=self._conversation_session_id(cm),
            agent_id=self.current_agent_id,
        )
        return failure

    async def _call_llm_with_retry(
        self,
        api_client: APIClient,
        messages: list[dict[str, Any]],
        streaming: bool | None,
        stream_callback: Callable | None,
        extra_kwargs: dict[str, Any],
        *,
        cm: ConversationManager | None = None,
        agent_id: str | None = None,
    ) -> str:
        """Run one provider step with bounded, observable recovery.

        Args:
            api_client: The API client to use
            messages: Formatted conversation messages
            streaming: Whether to use streaming
            stream_callback: Optional callback for streaming chunks
            extra_kwargs: Additional kwargs (tools, tool_choice, etc.)
            cm: Active request's scoped conversation manager.
            agent_id: Agent whose uncommitted stream should be discarded.

        Returns:
            Assistant response text

        Raises:
            LLMEmptyResponseError: If response is empty after retry
        """
        request_id, session_id = self._trace_request_fields()
        started = time.perf_counter()
        reset_usage = getattr(self, "_reset_provider_attempt_usage", None)
        if callable(reset_usage):
            reset_usage()
        record_usage = getattr(self, "_record_provider_attempt_usage", None)
        runtime_model_getter = getattr(self, "_get_runtime_model_config", None)
        runtime_model_config = (
            runtime_model_getter()
            if callable(runtime_model_getter)
            else getattr(self, "model_config", None)
        )

        async def before_retry(notice: RetryNotice) -> None:
            if cm is None:
                return
            self._persist_llm_request_lifecycle(cm, api_client)
            self._abort_streaming_response(cm, streaming, agent_id=agent_id)
            await emit_provider_event(
                getattr(cm, "core", None),
                "provider.retry",
                retry_properties(notice),
                session_id=self._conversation_session_id(cm),
                agent_id=agent_id,
            )

        _trace_log_info(
            "engine.llm_attempt.start request=%s session=%s model=%s provider=%s "
            "streaming=%s messages=%s tools=%s",
            request_id,
            session_id or "unknown",
            getattr(getattr(api_client, "model_config", None), "model", None),
            getattr(getattr(api_client, "model_config", None), "provider", None),
            streaming,
            len(messages),
            len(extra_kwargs.get("tools", []))
            if isinstance(extra_kwargs.get("tools"), list)
            else 0,
        )
        try:
            response = await call_llm_with_retry(
                api_client=api_client,
                messages=messages,
                streaming=streaming,
                stream_callback=stream_callback,
                extra_kwargs=extra_kwargs,
                model_config=runtime_model_config,
                usage_callback=(record_usage if callable(record_usage) else None),
                retry_policy=ProviderRetryPolicy.for_client(
                    api_client, runtime_model_config, getattr(self, "settings", None)
                ),
                on_retry=before_retry,
            )
            lifecycle = None
            lifecycle_getter = getattr(api_client, "get_last_request_lifecycle", None)
            if callable(lifecycle_getter):
                try:
                    lifecycle = lifecycle_getter()
                except Exception:
                    lifecycle = None
            usage = self._extract_usage_from_api_client(api_client)
            _trace_log_info(
                "engine.llm_attempt.done request=%s session=%s duration_ms=%.2f "
                "response_len=%s pending_tool_call=%s status=%s finish_reason=%s "
                "usage=%s",
                request_id,
                session_id or "unknown",
                (time.perf_counter() - started) * 1000,
                len(response or ""),
                self._handler_has_pending_tool_call(api_client),
                getattr(getattr(lifecycle, "status", None), "value", None),
                getattr(getattr(lifecycle, "finish_reason", None), "value", None),
                usage,
            )
            return response
        except LLMEmptyResponseError as exc:
            _trace_log_info(
                "engine.llm_attempt.empty request=%s session=%s duration_ms=%.2f "
                "diagnostic_id=%s",
                request_id,
                session_id or "unknown",
                (time.perf_counter() - started) * 1000,
                exc.diagnostic_id,
            )
            raise
        except LLMProviderError as exc:
            lifecycle = None
            lifecycle_getter = getattr(api_client, "get_last_request_lifecycle", None)
            if callable(lifecycle_getter):
                try:
                    lifecycle = lifecycle_getter()
                except Exception:
                    lifecycle = None
            _trace_log_info(
                "engine.llm_attempt.error request=%s session=%s duration_ms=%.2f "
                "retryable=%s category=%s status=%s diagnostic_id=%s",
                request_id,
                session_id or "unknown",
                (time.perf_counter() - started) * 1000,
                exc.retryable,
                getattr(getattr(exc, "error", None), "category", None),
                getattr(getattr(lifecycle, "status", None), "value", None),
                exc.diagnostic_id,
            )
            raise

    def _persist_llm_request_lifecycle(
        self,
        cm: ConversationManager,
        api_client: APIClient,
    ) -> None:
        """Persist latest provider request lifecycle on the active session."""

        getter = getattr(api_client, "get_last_request_lifecycle", None)
        if not callable(getter):
            return
        try:
            lifecycle = getter()
        except Exception:
            logger.debug("Failed to read provider request lifecycle", exc_info=True)
            return
        if lifecycle is None:
            return

        from penguin.multi.diagnostics import observe_provider_attempt

        observe_provider_attempt(lifecycle)
        session = None
        session_getter = getattr(cm, "get_current_session", None)
        if callable(session_getter):
            try:
                session = session_getter()
            except Exception:
                logger.debug("Failed to get current session", exc_info=True)
                session = None
        if session is None:
            conversation = getattr(cm, "conversation", None)
            session = getattr(conversation, "session", None)
        if session is None:
            return

        try:
            add_lifecycle = getattr(session, "add_llm_request_lifecycle", None)
            if callable(add_lifecycle):
                add_lifecycle(lifecycle)
                return

            record = (
                lifecycle.to_dict()
                if hasattr(lifecycle, "to_dict") and callable(lifecycle.to_dict)
                else lifecycle
            )
            if not isinstance(record, dict):
                return
            metadata = getattr(session, "metadata", None)
            if isinstance(metadata, dict):
                records = metadata.setdefault("llm_request_lifecycles", [])
                if isinstance(records, list):
                    records.append(dict(record))
        except Exception:
            logger.debug("Failed to persist provider request lifecycle", exc_info=True)

    def _build_reasoning_fallback_note(self, api_client: Any) -> str | None:
        """Return a fallback note when reasoning ran but no visible summary exists."""
        return build_reasoning_fallback_note(
            api_client,
            usage=self._extract_usage_from_api_client(api_client),
        )

    def _response_stream_scope(
        self, cm: ConversationManager, agent_id: str | None
    ) -> StreamScope:
        """Reuse the original request identity even after a session switch."""
        run_state = _CURRENT_ENGINE_RUN_STATE.get()
        if run_state is not None and run_state.stream_scope is not None:
            return run_state.stream_scope
        return resolve_stream_scope(
            conversation_manager=cm,
            execution_context=get_current_execution_context(),
            agent_id=agent_id or self.current_agent_id or self.default_agent_id,
            fallback_session_id=self._conversation_session_id(cm),
        )

    async def _inject_reasoning_fallback_note(
        self,
        cm: ConversationManager,
        api_client: Any,
        *,
        agent_id: str | None,
        session_id: str | None,
        conversation_id: str | None = None,
    ) -> None:
        """Inject fallback reasoning text into the active stream before finalize."""

        note = self._build_reasoning_fallback_note(api_client)
        if not note:
            return
        if not hasattr(cm, "core") or not cm.core:
            return

        request_id, request_session_id = self._trace_request_fields()
        _trace_log_info(
            "engine.reasoning.fallback request=%s session=%s agent=%s note=%r",
            request_id,
            request_session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            note,
        )

        await cm.core._handle_stream_chunk(
            note,
            message_type="reasoning",
            agent_id=agent_id or self.current_agent_id,
            session_id=session_id,
            conversation_id=conversation_id or session_id,
        )

    async def _finalize_streaming_response(
        self,
        cm: ConversationManager,
        assistant_response: str,
        streaming: bool | None,
        agent_id: str | None = None,
        api_client: Any | None = None,
    ) -> str:
        """Finalize streaming response and persist to conversation.

        Args:
            cm: Conversation manager
            assistant_response: Current response text
            streaming: Whether streaming was used

        Returns:
            Finalized response text (may be updated from streaming buffer)
        """
        request_id, request_session_id = self._trace_request_fields()
        _trace_log_info(
            "engine.stream.finalize.start request=%s session=%s agent=%s "
            "conv_session=%s streaming=%s response_len=%s",
            request_id,
            request_session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "unknown",
            streaming,
            len(assistant_response or ""),
        )
        # Each provider turn owns its own commit. Consecutive turns may emit
        # identical text and must retain separate native tool call groups.
        finalizer = getattr(
            getattr(cm, "core", None), "finalize_streaming_message", None
        )
        finalized = None
        scope = self._response_stream_scope(cm, agent_id)
        if streaming and callable(finalizer):
            try:
                await self._inject_reasoning_fallback_note(
                    cm,
                    api_client,
                    agent_id=scope.agent_id,
                    session_id=scope.session_id,
                    conversation_id=scope.conversation_id,
                )
                finalize_kwargs: dict[str, Any] = {
                    "agent_id": scope.agent_id,
                    "session_id": scope.session_id,
                    "conversation_id": scope.conversation_id,
                }
                try:
                    sig = inspect.signature(finalizer)
                except (TypeError, ValueError):
                    pass
                else:
                    store = getattr(cm.conversation, "session_manager", None)
                    if "target_conversation" in sig.parameters and callable(
                        getattr(type(store), "require_writable_session", None)
                    ):
                        store.require_writable_session(cm.conversation.session)
                        finalize_kwargs["target_conversation"] = cm.conversation
                    if (
                        api_client is not None
                        and handler_has_pending_tool_call(api_client)
                        and (
                            "has_pending_tool_calls" in sig.parameters
                            or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in sig.parameters.values()
                            )
                        )
                    ):
                        finalize_kwargs["has_pending_tool_calls"] = True
                finalized = finalizer(**finalize_kwargs)
            except BaseException:
                # Finalization itself can be cancelled during a reasoning
                # callback. Never append a second copy after an uncertain save.
                self._abort_streaming_response(cm, streaming, agent_id=agent_id)
                raise

        if finalized is not None:
            assistant_response = finalized.get("content") or assistant_response
        elif assistant_response or not streaming:
            # Some providers return all text without sending a single chunk.
            target = self._conversation_session_id(cm)
            if (
                scope.session_id
                and isinstance(target, str)
                and target != scope.session_id
            ):
                raise RuntimeError("Conversation changed during an assistant response")
            cm.conversation.add_assistant_message(assistant_response)

        _trace_log_info(
            "engine.stream.finalize.done request=%s session=%s agent=%s "
            "conv_session=%s response_len=%s finalized=%s",
            request_id,
            request_session_id or "unknown",
            agent_id or self.current_agent_id or self.default_agent_id,
            self._conversation_session_id(cm) or "unknown",
            len(assistant_response or ""),
            finalized is not None,
        )

        return assistant_response

    def _abort_streaming_response(
        self,
        cm: ConversationManager,
        streaming: bool | None,
        agent_id: str | None = None,
    ) -> None:
        """Discard uncommitted stream state after a failed provider attempt."""

        if not streaming or not hasattr(cm, "core") or not cm.core:
            return
        aborter = getattr(cm.core, "abort_streaming_message", None)
        if not callable(aborter):
            return
        try:
            scope = self._response_stream_scope(cm, agent_id)
            aborter(
                agent_id=scope.agent_id,
                session_id=scope.session_id,
                conversation_id=scope.conversation_id,
            )
        except Exception:
            logger.debug(
                "Failed to abort uncommitted streaming response", exc_info=True
            )

    async def _llm_stream(
        self, prompt: str, *, agent_id: str | None = None
    ) -> AsyncIterator[str]:
        """Helper to stream chunks to caller."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        done = object()
        closing = False

        async def run() -> None:
            try:
                # Prepare conversation
                cm, api_client, _tm, _ae = self._resolve_components(
                    agent_id or self.current_agent_id
                )
                cm.conversation.prepare_conversation(prompt)

                # Queue chunks directly so they keep their order and cannot
                # land after the end marker.
                def _cb(chunk: str, *_args: Any, **_kwargs: Any) -> None:
                    if not closing:
                        queue.put_nowait(chunk)

                # Call provider with streaming enabled
                packet = await prepare_context_packet(
                    cm.conversation,
                    api_client=api_client,
                    model_config=getattr(api_client, "model_config", None),
                    tool_kwargs={},
                    apply_notice=self._apply_agent_mode_notice,
                    artifact_dir=self._tool_output_artifact_dir(cm),
                    core=getattr(cm, "core", None),
                    agent_id=agent_id or self.current_agent_id or self.default_agent_id,
                )
                with packet.activate(api_client):
                    full_response = await api_client.get_response(
                        packet.messages,
                        stream=True,
                        stream_callback=_cb,
                    )
                if closing:
                    return

                # Persist full assistant response now that streaming done
                # add_assistant_message automatically strips action tags
                cm.conversation.add_assistant_message(full_response)
                cm.save()
            finally:
                # Always end the stream, including when the provider fails.
                queue.put_nowait(done)

        producer = loop.create_task(run())
        try:
            while True:
                chunk = await queue.get()
                if chunk is done:
                    break
                yield chunk
            # Surface a provider failure to the consumer.
            await producer
        finally:
            closing = True
            await stop_producer(producer)
