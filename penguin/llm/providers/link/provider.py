"""First-class Link-owned inference provider for Penguin."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx

from ...contracts import (
    ErrorCategory,
    FinishReason,
    LLMError,
    LLMPreparedRequest,
    LLMProviderCapabilities,
    LLMProviderError,
    LLMRequestLifecycle,
    LLMToolCall,
    LLMUsage,
    ProviderRequestStatus,
    StreamCallback,
    stable_payload_hash,
)
from ...provider_transform import build_llm_error, extract_retry_after_seconds
from ...request_state import RequestStateOwner, scoped_request
from ...retry import AttemptGroup, ProviderRetryPolicy, wait_for_retry
from .chat_completions_protocol import (
    build_chat_completions_body,
    normalize_chat_usage,
    parse_chat_completions_body,
)
from .fallback import OpenRouterFallback
from .responses_protocol import (
    build_responses_body,
    normalize_responses_usage,
    parse_responses_body,
)

if TYPE_CHECKING:
    from .context import LinkInferenceContext

LinkProtocol = Literal["responses", "chat_completions"]


@dataclass(frozen=True)
class LinkProviderConfig:
    """Static Link transport configuration; never carries user attribution."""

    base_url: str
    service_token: str = field(default="", repr=False)
    service_name: str = "penguin"
    protocol: LinkProtocol = "responses"
    idle_timeout_seconds: float | None = None
    runtime_token: str | None = field(default=None, repr=False)
    openrouter_fallback: OpenRouterFallback | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Reject missing, malformed, or mixed transport credentials.

        Raises:
            ValueError: Authentication is absent or ambiguous.
        """
        if self.openrouter_fallback is not None and (
            self.runtime_token is not None
            or self.protocol != "chat_completions"
            or not isinstance(self.openrouter_fallback, OpenRouterFallback)
        ):
            raise ValueError("Fallback requires an authorized Link service chat route.")
        if self.runtime_token is not None:
            if self.service_token or not re.fullmatch(
                r"lk-run-[A-Za-z0-9_-]{43}", self.runtime_token
            ):
                raise ValueError(
                    "A valid runtime token requires exclusive bearer authentication."
                )
        elif not self.service_token:
            raise ValueError("Link inference requires a service or runtime credential.")

    @classmethod
    def from_env(cls, *, base_url: str | None = None) -> LinkProviderConfig:
        protocol = os.getenv("LINK_INFERENCE_PROTOCOL", "responses").strip().lower()
        if protocol not in {"responses", "chat_completions"}:
            raise ValueError(
                "LINK_INFERENCE_PROTOCOL must be 'responses' or 'chat_completions'."
            )
        resolved_base_url = (
            base_url
            or os.getenv("LINK_INFERENCE_BASE_URL")
            or os.getenv("LINK_INFERENCE_URL")
            or "http://localhost:3001/api/v1"
        ).rstrip("/")
        service_token = (
            os.getenv("LINK_INFERENCE_SERVICE_TOKEN")
            or os.getenv("LINK_INTERNAL_SERVICE_SECRET")
            or ""
        ).strip()
        return cls(
            base_url=resolved_base_url,
            service_token=service_token,
            runtime_token=os.getenv("LINK_INFERENCE_RUNTIME_TOKEN"),
            service_name=os.getenv("LINK_INFERENCE_SERVICE_NAME", "penguin"),
            protocol=cast("LinkProtocol", protocol),
        )


class LinkProvider(RequestStateOwner):
    """Send one Penguin model invocation through Link's authorized broker."""

    provider = "link"

    def __init__(
        self,
        *,
        model_config: Any,
        context: LinkInferenceContext,
        config: LinkProviderConfig,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if context.provider_state_owner != "link_managed":
            raise ValueError("LinkProvider requires provider_state_owner=link_managed.")
        if context.execution_source != "link_gateway":
            raise ValueError("LinkProvider requires execution_source=link_gateway.")
        if context.settlement_mode != "debit_link_credits":
            raise ValueError(
                "LinkProvider requires settlement_mode=debit_link_credits."
            )
        self.model_config = model_config
        self.context = context
        self.config = config
        self._http_client = http_client

    def get_capabilities(self) -> LLMProviderCapabilities:
        return LLMProviderCapabilities(
            provider="link",
            model=str(self.model_config.model),
            native_tools=True,
            streaming=True,
            reasoning=bool(getattr(self.model_config, "supports_reasoning", False)),
            vision=False,
            max_context_tokens=getattr(
                self.model_config, "max_context_window_tokens", None
            ),
            max_output_tokens=getattr(self.model_config, "max_output_tokens", None),
            provider_data={"protocol": self.config.protocol},
        )

    async def prepare_request(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        invocation_id = str(kwargs.pop("invocation_id", "") or uuid.uuid4())
        protocol, route, body = self._build_request(
            messages=messages,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            kwargs=kwargs,
        )
        return LLMPreparedRequest(
            provider="link",
            model=str(self.model_config.model),
            protocol=protocol,
            route=route,
            body=body,
            transport="link_sse" if stream else "link_http",
            headers=self._headers(invocation_id, include_secret=False),
            capabilities=self.get_capabilities(),
            diagnostics={"invocation_id": invocation_id},
            provider_data={"execution_source": "link_gateway"},
        )

    @property
    def owns_reconnects(self) -> bool:
        """Standalone runtime-token calls handle pre-dispatch reconnects."""
        return (
            self.config.runtime_token is not None
            and self.config.protocol == "chat_completions"
        )

    async def get_response(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: StreamCallback | None = None,
        **kwargs: Any,
    ) -> str:
        """Reconnect only before dispatch. Never resubmit an uncertain charge.

        Args:
            messages: Current context, including already-completed tool results.
            max_output_tokens: Explicit per-call output allowance.
            temperature: Sampling temperature.
            stream: Whether to read provider SSE.
            stream_callback: Receives only a successfully completed attempt.
            **kwargs: Native tool options and optional first invocation ID.

        Returns:
            Text from the completed model attempt.

        Raises:
            LLMProviderError: An authoritative provider or authorization failure.
            asyncio.CancelledError: User Stop or runtime shutdown.
        """
        recoverable = self.owns_reconnects
        runtime_managed = kwargs.pop("_runtime_managed_retries", False)
        reconnects = recoverable and not runtime_managed
        policy = ProviderRetryPolicy(
            max_retries=2 if reconnects else 0, initial_delay_seconds=1.0
        )
        group = AttemptGroup() if reconnects else None
        attempt = 0
        while True:
            attempt += 1
            chunks: list[tuple[str, str]] = []

            def collect(text: str, message_type: str = "assistant") -> None:
                chunks.append((text, message_type))

            try:
                result = await self._get_response_once(
                    messages,
                    max_output_tokens,
                    temperature,
                    stream,
                    collect if recoverable else stream_callback,
                    **kwargs,
                )
            except LLMProviderError as exc:
                if group is not None:
                    group.record(self._response.lifecycle, attempt)
                if (
                    group is None
                    or attempt > policy.max_retries
                    or not exc.retryable
                    or exc.error.provider_data.get("dispatch_state")
                    not in {"not_started", "provider_rejected"}
                    or chunks
                ):
                    raise
                group.previous_error_category = exc.category.value
                kwargs.pop("invocation_id", None)
                await wait_for_retry(
                    policy.delay(attempt, exc.retry_after_seconds),
                    self._response.lifecycle,
                )
                continue
            if group is not None:
                group.record(self._response.lifecycle, attempt)
            if recoverable:
                for text, message_type in chunks:
                    await _emit(stream_callback, text, message_type)
            return result

    @scoped_request
    async def _get_response_once(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: StreamCallback | None = None,
        **kwargs: Any,
    ) -> str:
        invocation_id = str(kwargs.pop("invocation_id", "") or uuid.uuid4())
        protocol, route, body = self._build_request(
            messages=messages,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            kwargs=kwargs,
        )
        lifecycle = LLMRequestLifecycle(
            request_id=invocation_id,
            provider="link",
            model=str(self.model_config.model),
            status=ProviderRequestStatus.RUNNING,
            stream=stream,
            transport="link_sse" if stream else "link_http",
            request_payload_hash=stable_payload_hash(body),
            started_at=time.time(),
            last_event_at=time.time(),
            provider_data={"protocol": protocol, "route": route},
        )
        self._response.lifecycle = lifecycle

        try:
            client = await self._client()
            if stream:
                result = await self._stream_response(
                    client=client,
                    route=route,
                    body=body,
                    headers=self._headers(invocation_id),
                    protocol=protocol,
                    callback=stream_callback,
                    lifecycle=lifecycle,
                )
            else:
                async with client.stream(
                    "POST",
                    f"{self.config.base_url}/{route}",
                    json=body,
                    headers=self._headers(invocation_id),
                    timeout=self.config.idle_timeout_seconds,
                    follow_redirects=False,
                ) as response:
                    lifecycle.advance(
                        ProviderRequestStatus.RUNNING, event_type="response_headers"
                    )
                    await response.aread()
                await self._raise_for_link_error(response, lifecycle)
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError("Link returned a non-object inference response.")
                if protocol == "responses":
                    response_status = str(payload.get("status") or "completed")
                    output_limit_incomplete = (
                        response_status == "incomplete"
                        and _responses_incomplete_reason(payload) == "max_output_tokens"
                    )
                    if response_status != "completed" and not output_limit_incomplete:
                        event_type = f"response.{response_status}"
                        raise LLMProviderError(
                            build_llm_error(
                                message=_responses_stream_error_message(
                                    event_type,
                                    payload,
                                    payload,
                                ),
                                provider="link",
                                model=str(self.model_config.model),
                                category=ErrorCategory.RUNTIME,
                                retryable=False,
                                provider_data={
                                    "dispatch_outcome": "terminal_failure",
                                    "response_status": response_status,
                                },
                            )
                        )
                result = self._parse_buffered(protocol, payload)
                lifecycle.terminal_event = "completion"
                self._capture_response_headers(response.headers)

            text, reasoning, tool_calls, usage, finish, provider_data = result
            self._response.usage = usage.to_dict()
            self._response.reasoning = reasoning
            self._tool_calls.discard()
            if provider_data.get("status") == "incomplete":
                finish = FinishReason.LENGTH
            if finish is FinishReason.ERROR or (
                tool_calls
                and finish in {FinishReason.LENGTH, FinishReason.CONTENT_FILTER}
            ):
                # Never release a tool from a truncated or failed completion,
                # even when its arguments happen to be syntactically valid.
                raise LLMProviderError(
                    build_llm_error(
                        message="Link inference stopped before a usable completion.",
                        provider="link",
                        model=str(self.model_config.model),
                        category=ErrorCategory.BAD_REQUEST,
                        finish_reason=finish,
                        retryable=False,
                        provider_data={
                            "dispatch_outcome": "terminal_failure",
                            "tool_call_started": bool(tool_calls),
                        },
                    )
                )
            for call in tool_calls:
                self._tool_calls.add(
                    {
                        "item_id": call.item_id,
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": call.arguments,
                    }
                )
            self._response.finish_reason = finish
            self._response.provider_data.update(provider_data)
            lifecycle.advance(
                ProviderRequestStatus.COMPLETED,
                finish_reason=finish,
                provider_response_id=_optional_str(provider_data.get("response_id")),
                provider_data=self._response.provider_data,
            )
            return text
        except asyncio.CancelledError:
            lifecycle.advance(ProviderRequestStatus.CANCELLED)
            raise
        except LLMProviderError as error:
            self._response.error = error.error
            lifecycle.finish(error=error.error, finish_reason=None)
            raise
        except (httpx.HTTPError, asyncio.TimeoutError) as error:
            # Only errors before a connection is established prove the broker
            # did not accept the invocation. Read/write errors are ambiguous.
            not_started = (
                isinstance(
                    error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
                )
                and lifecycle.status is ProviderRequestStatus.RUNNING
                and lifecycle.last_event_type is None
            )
            fallback = self.config.openrouter_fallback
            if (
                fallback is not None
                and not_started
                and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
            ):
                return await self._complete_fallback(
                    fallback, lifecycle, body, stream_callback if stream else None
                )
            llm_error = build_llm_error(
                message=(
                    "Link inference connection failed before dispatch."
                    if not_started
                    else "Link inference transport outcome is uncertain."
                ),
                provider="link",
                model=str(self.model_config.model),
                category=(
                    ErrorCategory.TIMEOUT
                    if isinstance(error, (httpx.TimeoutException, asyncio.TimeoutError))
                    else ErrorCategory.NETWORK
                ),
                retryable=not_started,
                provider_data={"dispatch_state": "not_started"}
                if not_started
                else {"dispatch_outcome": "uncertain"},
            )
            self._response.error = llm_error
            lifecycle.finish(error=llm_error, finish_reason=None)
            raise LLMProviderError(llm_error) from error
        except Exception as error:
            llm_error = build_llm_error(
                message="Link inference response handling failed.",
                provider="link",
                model=str(self.model_config.model),
                category=ErrorCategory.RUNTIME,
                retryable=False,
                provider_data={"dispatch_outcome": "uncertain"},
            )
            self._response.error = llm_error
            lifecycle.finish(error=llm_error, finish_reason=None)
            raise LLMProviderError(llm_error) from error

    async def _complete_fallback(
        self,
        fallback: OpenRouterFallback,
        lifecycle: LLMRequestLifecycle,
        body: dict[str, Any],
        callback: StreamCallback | None,
    ) -> str:
        """Retain the Link invocation and release output only after settlement."""
        lifecycle.transport = "link_openrouter_fallback"
        try:
            result = await fallback.complete(
                context=self.context,
                invocation_id=lifecycle.request_id,
                original_hash=lifecycle.request_payload_hash or "",
                body=body,
                service_token=self.config.service_token,
            )
            self._response.usage = result.usage.to_dict()
            self._response.reasoning = result.reasoning
            self._response.finish_reason = result.finish
            self._response.provider_data.update(
                dispatch_state="accepted", settlement_mode=self.context.settlement_mode
            )
            await _emit(callback, result.reasoning, "reasoning")
            await _emit(callback, result.text, "assistant")
            self._tool_calls.add_complete_batch(result.calls)
            lifecycle.terminal_event = "completion"
            lifecycle.advance(
                ProviderRequestStatus.COMPLETED,
                finish_reason=result.finish,
                provider_response_id=result.response_id,
                provider_data=self._response.provider_data,
            )
            return result.text
        except asyncio.CancelledError:
            lifecycle.advance(ProviderRequestStatus.CANCELLED)
            raise
        except Exception:
            # From reservation onward only Link can reconcile billing. Never
            # expose provider bodies, opaque grants or raw integration errors.
            settled = self._response.provider_data.get("dispatch_state") == "accepted"
            error = build_llm_error(
                message=(
                    "Link fallback settled, but output delivery failed."
                    if settled
                    else "Link fallback could not be confirmed. Do not resubmit."
                ),
                provider="link",
                model=lifecycle.model,
                category=ErrorCategory.RUNTIME,
                retryable=False,
                finish_reason=FinishReason.ERROR,
                provider_data=(
                    {
                        "dispatch_state": "accepted",
                        "dispatch_outcome": "terminal_failure",
                    }
                    if settled
                    else {"dispatch_outcome": "uncertain"}
                ),
            )
            self._response.error = error
            self._response.finish_reason = FinishReason.ERROR
            lifecycle.finish(error=error, finish_reason=FinishReason.ERROR)
            raise LLMProviderError(error) from None

    def count_tokens(self, content: Any) -> int:
        """Return a conservative local estimate; Link owns billing counts."""

        text = content if isinstance(content, str) else json.dumps(content, default=str)
        return max((len(text) + 3) // 4, 1)

    def get_last_usage(self) -> dict[str, Any]:
        return dict(self._response.usage)

    def get_last_error(self) -> LLMError | None:
        return self._response.error

    def get_last_request_lifecycle(self) -> LLMRequestLifecycle | None:
        return self._response.lifecycle

    def get_last_finish_reason(self) -> FinishReason:
        return self._response.finish_reason

    def get_last_reasoning(self) -> str:
        return self._response.reasoning

    def has_pending_tool_call(self) -> bool:
        return self._tool_calls.has_pending()

    def get_and_clear_last_tool_call(self) -> dict[str, Any] | None:
        calls = self.get_and_clear_pending_tool_calls()
        return calls[-1] if calls else None

    def get_and_clear_pending_tool_calls(self) -> list[dict[str, Any]]:
        return self._tool_calls.drain()

    async def _client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        # Import lazily to avoid api_client -> registry -> provider cycles.
        from ...api_client import ConnectionPoolManager

        return await ConnectionPoolManager.get_instance().get_client(
            self.config.base_url
        )

    def _build_request(
        self,
        *,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None,
        temperature: float | None,
        stream: bool,
        kwargs: dict[str, Any],
    ) -> tuple[LinkProtocol, str, dict[str, Any]]:
        maximum = max_output_tokens or getattr(
            self.model_config, "max_output_tokens", None
        )
        if not isinstance(maximum, int) or maximum <= 0:
            raise ValueError(
                "Link-managed inference requires a positive bounded maximum output."
            )
        tools = kwargs.pop("tools", None)
        tool_choice = kwargs.pop("tool_choice", None)
        reasoning = kwargs.pop("reasoning", None)
        if reasoning is None:
            effort = getattr(self.model_config, "reasoning_effort", None)
            reasoning = {"effort": effort} if effort else None
        if kwargs:
            # Do not forward provider-specific knobs across the Link boundary.
            unsupported = ", ".join(sorted(kwargs))
            raise ValueError(f"Unsupported Link inference options: {unsupported}")
        if self.config.protocol == "responses":
            function_tools = (
                [
                    tool
                    for tool in tools
                    if isinstance(tool, dict) and tool.get("type") == "function"
                ]
                if isinstance(tools, list)
                else tools
            )
            return (
                "responses",
                "responses",
                build_responses_body(
                    model=str(self.model_config.model),
                    messages=messages,
                    max_output_tokens=maximum,
                    temperature=temperature,
                    stream=stream,
                    tools=function_tools,
                    tool_choice=tool_choice,
                    reasoning=reasoning,
                ),
            )
        return (
            "chat_completions",
            "chat/completions",
            build_chat_completions_body(
                model=str(self.model_config.model),
                messages=messages,
                max_output_tokens=maximum,
                temperature=temperature,
                stream=stream,
                tools=tools,
                tool_choice=tool_choice,
                reasoning=reasoning,
            ),
        )

    def _headers(
        self, invocation_id: str, *, include_secret: bool = True
    ) -> dict[str, str]:
        headers = {
            "Accept": "text/event-stream, application/json",
            "Content-Type": "application/json",
            **self.context.headers(invocation_id),
        }
        if include_secret:
            if self.config.runtime_token is not None:
                headers["Authorization"] = f"Bearer {self.config.runtime_token}"
            else:
                headers["X-Link-Service-Name"] = self.config.service_name
                headers["X-Link-Service-Auth"] = self.config.service_token
        return headers

    async def _stream_response(
        self,
        *,
        client: httpx.AsyncClient,
        route: str,
        body: dict[str, Any],
        headers: dict[str, str],
        protocol: LinkProtocol,
        callback: StreamCallback | None,
        lifecycle: LLMRequestLifecycle,
    ) -> tuple[str, str, list[LLMToolCall], LLMUsage, FinishReason, dict[str, Any]]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: dict[int, dict[str, str]] = {}
        usage = LLMUsage()
        finish = FinishReason.UNKNOWN
        response_id: str | None = None
        terminal_event_seen = False
        async with client.stream(
            "POST",
            f"{self.config.base_url}/{route}",
            json=body,
            headers=headers,
            timeout=httpx.Timeout(self.config.idle_timeout_seconds),
            follow_redirects=False,
        ) as response:
            lifecycle.advance(
                ProviderRequestStatus.RUNNING, event_type="response_headers"
            )
            await self._raise_for_link_error(response, lifecycle)
            self._capture_response_headers(response.headers)
            lifecycle.advance(ProviderRequestStatus.STREAMING)
            async for line in response.aiter_lines():
                lifecycle.last_event_at = time.time()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    # Link preserves provider SSE delivery even when an
                    # optional metadata frame is malformed. Ignore that frame
                    # rather than converting completed provider work into a
                    # retryable Penguin turn.
                    continue
                if not isinstance(event, dict):
                    continue
                if protocol == "chat_completions" and isinstance(
                    event.get("error"), dict
                ):
                    failure = event["error"]
                    raise LLMProviderError(
                        build_llm_error(
                            message=str(
                                failure.get("message") or "Link inference failed."
                            ),
                            provider="link",
                            model=str(self.model_config.model),
                            category=ErrorCategory.RUNTIME,
                            retryable=False,
                            provider_data={"dispatch_outcome": "terminal_failure"},
                        )
                    )
                if protocol == "responses":
                    delta = _optional_str(event.get("delta"))
                    event_type = str(event.get("type") or "")
                    response_payload = event.get("response")
                    if isinstance(response_payload, dict):
                        response_id = response_id or _optional_str(
                            response_payload.get("id")
                        )
                        if isinstance(response_payload.get("usage"), dict):
                            usage = normalize_responses_usage(
                                response_payload.get("usage")
                            )
                    if (
                        event_type
                        in {
                            "response.output_text.delta",
                            "response.refusal.delta",
                        }
                        and delta
                    ):
                        text_parts.append(delta)
                        await _emit(callback, delta, "assistant")
                    elif "reasoning" in event_type and delta:
                        reasoning_parts.append(delta)
                        await _emit(callback, delta, "reasoning")
                    elif event_type == "response.output_item.done":
                        item = event.get("item")
                        if (
                            isinstance(item, dict)
                            and item.get("type") == "function_call"
                        ):
                            index = len(tool_calls)
                            tool_calls[index] = {
                                "id": str(item.get("call_id") or ""),
                                "name": str(item.get("name") or ""),
                                "arguments": str(item.get("arguments") or "{}"),
                            }
                    elif event_type == "response.completed":
                        finish = FinishReason.STOP
                        lifecycle.terminal_event = event_type
                        terminal_event_seen = True
                    elif (
                        event_type == "response.incomplete"
                        and _responses_incomplete_reason(response_payload)
                        == "max_output_tokens"
                    ):
                        finish = FinishReason.LENGTH
                        lifecycle.terminal_event = event_type
                        terminal_event_seen = True
                    elif event_type in {
                        "response.failed",
                        "response.incomplete",
                        "response.error",
                        "error",
                    }:
                        raise LLMProviderError(
                            build_llm_error(
                                message=_responses_stream_error_message(
                                    event_type,
                                    event,
                                    response_payload,
                                ),
                                provider="link",
                                model=str(self.model_config.model),
                                category=ErrorCategory.RUNTIME,
                                retryable=False,
                                provider_data={
                                    "dispatch_outcome": "terminal_failure",
                                    "stream_event": event_type,
                                },
                            )
                        )
                else:
                    response_id = response_id or _optional_str(event.get("id"))
                    if isinstance(event.get("usage"), dict):
                        usage = normalize_chat_usage(event.get("usage"))
                    choices = event.get("choices")
                    choice = choices[0] if isinstance(choices, list) and choices else {}
                    choice = choice if isinstance(choice, dict) else {}
                    delta_payload = choice.get("delta")
                    delta_payload = (
                        delta_payload if isinstance(delta_payload, dict) else {}
                    )
                    text_delta = _optional_str(delta_payload.get("content"))
                    reasoning_delta = _optional_str(delta_payload.get("reasoning"))
                    if text_delta:
                        text_parts.append(text_delta)
                        await _emit(callback, text_delta, "assistant")
                    if reasoning_delta:
                        reasoning_parts.append(reasoning_delta)
                        await _emit(callback, reasoning_delta, "reasoning")
                    raw_tools = delta_payload.get("tool_calls")
                    if isinstance(raw_tools, list):
                        for raw in raw_tools:
                            if not isinstance(raw, dict):
                                continue
                            index = int(raw.get("index") or 0)
                            current = tool_calls.setdefault(
                                index, {"id": "", "name": "", "arguments": ""}
                            )
                            current["id"] = str(raw.get("id") or current["id"])
                            function = raw.get("function")
                            if isinstance(function, dict):
                                current["name"] += str(function.get("name") or "")
                                current["arguments"] += str(
                                    function.get("arguments") or ""
                                )
                    from ...provider_transform import normalize_finish_reason

                    candidate_finish = normalize_finish_reason(
                        choice.get("finish_reason")
                    )
                    if candidate_finish != FinishReason.UNKNOWN:
                        finish = candidate_finish
                        lifecycle.terminal_event = "finish_reason"
                        terminal_event_seen = True

        if not terminal_event_seen:
            raise LLMProviderError(
                build_llm_error(
                    message=(
                        "Link inference stream ended without a protocol terminal "
                        "event; the provider outcome is uncertain."
                    ),
                    provider="link",
                    model=str(self.model_config.model),
                    category=ErrorCategory.NETWORK,
                    retryable=False,
                    provider_data={
                        "dispatch_outcome": "uncertain",
                        "protocol": protocol,
                    },
                )
            )

        normalized_tools = [
            LLMToolCall(
                name=value["name"],
                arguments=value["arguments"] or "{}",
                call_id=value["id"] or None,
            )
            for _, value in sorted(tool_calls.items())
        ]
        if normalized_tools and finish is FinishReason.STOP:
            finish = FinishReason.TOOL_CALLS
        return (
            "".join(text_parts),
            "".join(reasoning_parts),
            normalized_tools,
            usage,
            finish,
            {"response_id": response_id},
        )

    def _parse_buffered(
        self, protocol: LinkProtocol, payload: dict[str, Any]
    ) -> tuple[str, str, list[LLMToolCall], LLMUsage, FinishReason, dict[str, Any]]:
        if protocol == "responses":
            return parse_responses_body(payload)
        return parse_chat_completions_body(payload)

    async def _raise_for_link_error(
        self,
        response: httpx.Response,
        lifecycle: LLMRequestLifecycle,
    ) -> None:
        if response.is_success:
            return
        # ``httpx.AsyncClient.stream`` does not buffer response content.
        # Read Link's error body before inspecting JSON/text so the original
        # broker error is preserved instead of being masked by ResponseNotRead.
        raw_content = await response.aread()
        try:
            payload = json.loads(raw_content)
        except Exception:
            payload = {}
        error_payload = payload.get("error") if isinstance(payload, dict) else None
        error_payload = error_payload if isinstance(error_payload, dict) else {}
        fallback_detail = raw_content.decode(errors="replace").strip()
        detail = str(
            error_payload.get("message") or fallback_detail or response.reason_phrase
        )
        dispatch_state = response.headers.get("x-link-dispatch-state", "unknown")
        retryable = (
            response.status_code == 429
            and dispatch_state in {"not_started", "provider_rejected"}
        ) or (
            response.status_code
            in {500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 527, 529}
            and dispatch_state == "not_started"
        )
        error = build_llm_error(
            message=detail,
            provider="link",
            model=str(self.model_config.model),
            status_code=response.status_code,
            retry_after_seconds=extract_retry_after_seconds(response),
            retryable=retryable,
            provider_data={
                "dispatch_state": dispatch_state,
                "link_error": error_payload,
            },
        )
        lifecycle.provider_data["dispatch_state"] = dispatch_state
        raise LLMProviderError(error)

    def _capture_response_headers(self, headers: httpx.Headers) -> None:
        names = {
            "x-link-inference-request-id": "request_id",
            "x-link-execution-source": "execution_source",
            "x-link-settlement-mode": "settlement_mode",
            "x-link-meter-event-key": "meter_event_key",
        }
        for header, key in names.items():
            value = headers.get(header)
            if value:
                self._response.provider_data[key] = value


def _responses_stream_error_message(
    event_type: str,
    event: dict[str, Any],
    response: Any,
) -> str:
    """Extract a stable diagnostic from a terminal Responses failure event."""

    candidates: list[Any] = [event.get("message"), event.get("error")]
    if isinstance(response, dict):
        candidates.extend(
            [
                response.get("error"),
                response.get("incomplete_details"),
                response.get("status_details"),
            ]
        )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, dict):
            message = candidate.get("message") or candidate.get("reason")
            if isinstance(message, str) and message.strip():
                return message.strip()
    return f"Link inference stream ended with {event_type}."


def _responses_incomplete_reason(response: Any) -> str | None:
    """Return the normalized Responses incomplete reason, when present."""

    if not isinstance(response, dict):
        return None
    details = response.get("incomplete_details")
    if not isinstance(details, dict):
        return None
    reason = details.get("reason")
    if not isinstance(reason, str):
        return None
    normalized = reason.strip().lower()
    return normalized or None


async def _emit(callback: StreamCallback | None, text: str, message_type: str) -> None:
    if callback is None or not text:
        return
    result = callback(text, message_type)
    if inspect.isawaitable(result):
        await result


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


__all__ = ["LinkProtocol", "LinkProvider", "LinkProviderConfig"]
