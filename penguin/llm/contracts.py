from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Protocol,
    Union,
    runtime_checkable,
)

StreamCallback = Callable[[str, str], Any]

logger = logging.getLogger(__name__)


def stable_payload_hash(payload: Any) -> str:
    """Return a stable diagnostic hash for provider request payloads."""

    payload_text = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload_text.encode("utf-8")).hexdigest()


class FinishReason(str, Enum):
    """Canonical finish reasons across provider implementations."""

    STOP = "stop"
    LENGTH = "length"
    TOOL_CALLS = "tool_calls"
    CONTENT_FILTER = "content_filter"
    ERROR = "error"
    UNKNOWN = "unknown"


class StreamEventType(str, Enum):
    """Canonical internal stream event grammar."""

    TEXT_START = "text_start"
    TEXT_DELTA = "text_delta"
    TEXT_END = "text_end"
    REASONING_START = "reasoning_start"
    REASONING_DELTA = "reasoning_delta"
    REASONING_END = "reasoning_end"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    FINISH = "finish"
    ERROR = "error"


class ErrorCategory(str, Enum):
    """Canonical error categories for retries and diagnostics."""

    AUTH = "auth"
    BILLING = "billing"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    NETWORK = "network"
    BAD_REQUEST = "bad_request"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    RUNTIME = "runtime"
    UNKNOWN = "unknown"


class ProviderRequestStatus(str, Enum):
    """Canonical lifecycle states for one provider model request."""

    PENDING = "pending"
    RUNNING = "running"
    STREAMING = "streaming"
    DISCONNECTED = "disconnected"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


_FINAL_REQUEST_STATUSES = frozenset(
    {ProviderRequestStatus.COMPLETED, ProviderRequestStatus.CANCELLED}
)
_FAILED_REQUEST_STATUSES = frozenset(
    {ProviderRequestStatus.DISCONNECTED, ProviderRequestStatus.FAILED}
)
_ENDED_REQUEST_STATUSES = _FINAL_REQUEST_STATUSES | _FAILED_REQUEST_STATUSES


def next_request_status(
    current: ProviderRequestStatus, requested: ProviderRequestStatus
) -> ProviderRequestStatus:
    """Return the status a request moves to when ``requested`` is asked for.

    - ``COMPLETED`` and ``CANCELLED`` are final: nothing changes them.
    - A failed attempt (``DISCONNECTED``, ``FAILED``) can only be retried.
    - ``RETRYING`` is reached only from a failed attempt, and ends
      ``CANCELLED`` or ``FAILED``; a successful retry is a new request.
    - An active request (``PENDING``, ``RUNNING``, ``STREAMING``) can move
      anywhere except ``RETRYING``.

    A refused transition returns ``current``.
    """
    if requested is current:
        return current
    if current in _FINAL_REQUEST_STATUSES:
        return current
    if current in _FAILED_REQUEST_STATUSES:
        return requested if requested is ProviderRequestStatus.RETRYING else current
    if current is ProviderRequestStatus.RETRYING:
        return (
            requested
            if requested
            in {ProviderRequestStatus.CANCELLED, ProviderRequestStatus.FAILED}
            else current
        )
    return current if requested is ProviderRequestStatus.RETRYING else requested


class LLMCallStatus(str, Enum):
    """Canonical outcome for one provider sampling attempt."""

    COMPLETED = "completed"
    RETRYABLE_ERROR = "retryable_error"
    FATAL_ERROR = "fatal_error"
    CANCELLED = "cancelled"


@dataclass
class LLMProviderCapabilities:
    """Provider/model capabilities consumed by higher-level runtime layers."""

    provider: str = ""
    model: str = ""
    native_tools: bool = False
    streaming: bool = True
    reasoning: bool = False
    vision: bool = False
    prompt_cache: bool = False
    resumable: bool = False
    background: bool = False
    reasoning_efforts: Optional[tuple[str, ...]] = None
    max_context_tokens: Optional[int] = None
    max_output_tokens: Optional[int] = None
    provider_data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize capability metadata for diagnostics/UI payloads."""

        return {
            "provider": self.provider,
            "model": self.model,
            "native_tools": self.native_tools,
            "streaming": self.streaming,
            "reasoning": self.reasoning,
            "vision": self.vision,
            "prompt_cache": self.prompt_cache,
            "resumable": self.resumable,
            "background": self.background,
            "reasoning_efforts": (
                list(self.reasoning_efforts)
                if self.reasoning_efforts is not None
                else None
            ),
            "max_context_tokens": self.max_context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "provider_data": dict(self.provider_data or {}),
        }


@dataclass
class LLMPreparedRequest:
    """Provider-native request shape prepared without sending network traffic."""

    provider: str
    model: str
    protocol: str
    route: str
    body: Dict[str, Any]
    url: str = ""
    transport: str = ""
    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    request_payload_hash: str = ""
    capabilities: Optional[LLMProviderCapabilities] = None
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    provider_data: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.request_payload_hash:
            self.request_payload_hash = stable_payload_hash(self.body)

    def _redacted_headers(self) -> Dict[str, str]:
        """Return diagnostic-safe headers without provider credentials."""

        sensitive_names = {
            "authorization",
            "modal-key",
            "modal-secret",
            "proxy-authorization",
            "x-api-key",
        }
        return {
            name: "[REDACTED]" if name.lower() in sensitive_names else value
            for name, value in (self.headers or {}).items()
        }

    def to_dict(self) -> Dict[str, Any]:
        """Serialize prepared request metadata for tests and inspection."""

        return {
            "provider": self.provider,
            "model": self.model,
            "protocol": self.protocol,
            "route": self.route,
            "url": self.url,
            "body": dict(self.body or {}),
            "transport": self.transport,
            "headers": self._redacted_headers(),
            "request_payload_hash": self.request_payload_hash,
            "capabilities": self.capabilities.to_dict()
            if isinstance(self.capabilities, LLMProviderCapabilities)
            else None,
            "diagnostics": dict(self.diagnostics or {}),
            "provider_data": dict(self.provider_data or {}),
        }


@dataclass
class LLMRequestLifecycle:
    """Observable lifecycle metadata for one provider model request."""

    request_id: str
    provider: str
    model: str
    status: ProviderRequestStatus = ProviderRequestStatus.PENDING
    stream: bool = False
    transport: str = ""
    request_payload_hash: Optional[str] = None
    attempt: int = 1
    started_at: float = 0.0
    last_event_at: float = 0.0
    ended_at: Optional[float] = None
    provider_response_id: Optional[str] = None
    last_event_type: Optional[str] = None
    finish_reason: Optional[FinishReason] = None
    error: Optional[LLMError] = None
    provider_data: Dict[str, Any] = field(default_factory=dict)
    terminal_event: str | None = None
    attempt_group_id: str | None = None
    previous_request_id: str | None = None
    previous_error_category: str | None = None

    def to_dict(self) -> Dict[str, Any]:
        """Serialize lifecycle metadata for session storage."""

        return {
            "request_id": self.request_id,
            "provider": self.provider,
            "model": self.model,
            "status": self.status.value,
            "stream": self.stream,
            "transport": self.transport,
            "request_payload_hash": self.request_payload_hash,
            "attempt": self.attempt,
            "attempt_group_id": self.attempt_group_id,
            "previous_request_id": self.previous_request_id,
            "previous_error_category": self.previous_error_category,
            "started_at": self.started_at,
            "last_event_at": self.last_event_at,
            "ended_at": self.ended_at,
            "provider_response_id": self.provider_response_id,
            "last_event_type": self.last_event_type,
            "terminal_event": self.terminal_event,
            "finish_reason": self.finish_reason.value
            if isinstance(self.finish_reason, FinishReason)
            else self.finish_reason,
            "error": self.error.to_dict() if isinstance(self.error, LLMError) else None,
            "provider_data": dict(self.provider_data or {}),
        }

    def advance(
        self,
        status: ProviderRequestStatus,
        *,
        event_type: Optional[str] = None,
        provider_response_id: Optional[str] = None,
        finish_reason: Optional[FinishReason] = None,
        error: Optional["LLMError"] = None,
        provider_data: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Record one lifecycle event if :func:`next_request_status` allows it.

        A refused transition changes nothing, so a late event cannot reopen or
        relabel a request that has already ended.

        Returns:
            Whether the event was recorded.
        """
        if next_request_status(self.status, status) is not status:
            logger.debug(
                "Ignored lifecycle transition %s -> %s for request %s",
                self.status.value,
                status.value,
                self.request_id,
            )
            return False
        timestamp = time.time() if now is None else now
        if status is not self.status and status in _ENDED_REQUEST_STATUSES:
            self.ended_at = timestamp
        self.status = status
        self.last_event_at = timestamp
        if event_type:
            self.last_event_type = event_type
            if self.terminal_event is None and event_type in {
                "response.completed",
                "response.incomplete",
                "response.failed",
                "response.cancelled",
                "message_stop",
                "error",
            }:
                self.terminal_event = event_type
        if provider_response_id:
            self.provider_response_id = provider_response_id
        if finish_reason is not None:
            self.finish_reason = finish_reason
        if error is not None:
            self.error = error
        if provider_data:
            self.provider_data.update(dict(provider_data))
        return True

    def finish(
        self,
        *,
        error: Optional["LLMError"],
        finish_reason: Optional[FinishReason],
        now: Optional[float] = None,
    ) -> bool:
        """End the request: failed with ``error`` if given, else completed."""
        if error is None:
            return self.advance(
                ProviderRequestStatus.COMPLETED, finish_reason=finish_reason, now=now
            )
        status = (
            ProviderRequestStatus.DISCONNECTED
            if error.category in {ErrorCategory.NETWORK, ErrorCategory.TIMEOUT}
            else ProviderRequestStatus.FAILED
        )
        return self.advance(
            status,
            finish_reason=error.finish_reason or finish_reason,
            error=error,
            now=now,
        )

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "LLMRequestLifecycle":
        """Deserialize lifecycle metadata from session storage."""

        status = payload.get("status") or ProviderRequestStatus.PENDING
        if not isinstance(status, ProviderRequestStatus):
            try:
                status = ProviderRequestStatus(str(status))
            except Exception:
                status = ProviderRequestStatus.PENDING

        finish_reason = payload.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, FinishReason):
            try:
                finish_reason = FinishReason(str(finish_reason))
            except Exception:
                finish_reason = FinishReason.UNKNOWN

        error_payload = payload.get("error")
        error = (
            LLMError.from_dict(error_payload)
            if isinstance(error_payload, dict)
            else None
        )

        return cls(
            request_id=str(payload.get("request_id") or ""),
            provider=str(payload.get("provider") or ""),
            model=str(payload.get("model") or ""),
            status=status,
            stream=bool(payload.get("stream", False)),
            transport=str(payload.get("transport") or ""),
            request_payload_hash=payload.get("request_payload_hash"),
            attempt=int(payload.get("attempt") or 1),
            started_at=float(payload.get("started_at") or 0.0),
            last_event_at=float(payload.get("last_event_at") or 0.0),
            ended_at=payload.get("ended_at"),
            provider_response_id=payload.get("provider_response_id"),
            last_event_type=payload.get("last_event_type"),
            terminal_event=payload.get("terminal_event"),
            attempt_group_id=payload.get("attempt_group_id"),
            previous_request_id=payload.get("previous_request_id"),
            previous_error_category=payload.get("previous_error_category"),
            finish_reason=finish_reason,
            error=error,
            provider_data=dict(payload.get("provider_data") or {}),
        )


@dataclass
class LLMToolCall:
    """Canonical representation of one tool call emitted by a provider."""

    name: str
    arguments: str = ""
    call_id: Optional[str] = None
    item_id: Optional[str] = None
    provider_data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMUsage:
    """Canonical normalized token/cost usage payload."""

    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    provider_data: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.total_tokens <= 0:
            self.total_tokens = max(
                self.input_tokens + self.output_tokens + self.reasoning_tokens,
                0,
            )

    @classmethod
    def from_dict(cls, payload: Optional[Dict[str, Any]]) -> "LLMUsage":
        """Build normalized usage from a provider dict when available."""

        if not isinstance(payload, dict):
            return cls()

        def _to_int(key: str) -> int:
            try:
                return int(payload.get(key) or 0)
            except Exception:
                return 0

        def _to_float(key: str) -> float:
            try:
                return float(payload.get(key) or 0.0)
            except Exception:
                return 0.0

        return cls(
            input_tokens=_to_int("input_tokens"),
            output_tokens=_to_int("output_tokens"),
            reasoning_tokens=_to_int("reasoning_tokens"),
            cache_read_tokens=_to_int("cache_read_tokens"),
            cache_write_tokens=_to_int("cache_write_tokens"),
            total_tokens=_to_int("total_tokens"),
            cost=_to_float("cost"),
            provider_data=dict(payload),
        )

    def to_dict(self) -> Dict[str, Any]:
        """Return a provider-agnostic usage payload."""

        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "total_tokens": self.total_tokens,
            "cost": self.cost,
        }


@dataclass
class LLMError:
    """Canonical normalized error payload for provider/runtime failures."""

    message: str
    category: ErrorCategory = ErrorCategory.UNKNOWN
    retryable: bool = False
    retry_after_seconds: Optional[float] = None
    status_code: Optional[int] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    finish_reason: Optional[FinishReason] = None
    provider_data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize canonical error metadata for diagnostics and storage."""

        return {
            "message": self.message,
            "category": self.category.value,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
            "status_code": self.status_code,
            "provider": self.provider,
            "model": self.model,
            "finish_reason": self.finish_reason.value
            if isinstance(self.finish_reason, FinishReason)
            else self.finish_reason,
            "provider_data": dict(self.provider_data or {}),
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "LLMError":
        """Deserialize canonical error metadata from storage."""

        category = payload.get("category") or ErrorCategory.UNKNOWN
        if not isinstance(category, ErrorCategory):
            try:
                category = ErrorCategory(str(category))
            except Exception:
                category = ErrorCategory.UNKNOWN

        finish_reason = payload.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, FinishReason):
            try:
                finish_reason = FinishReason(str(finish_reason))
            except Exception:
                finish_reason = FinishReason.UNKNOWN

        return cls(
            message=str(payload.get("message") or ""),
            category=category,
            retryable=bool(payload.get("retryable", False)),
            retry_after_seconds=payload.get("retry_after_seconds"),
            status_code=payload.get("status_code"),
            provider=payload.get("provider"),
            model=payload.get("model"),
            finish_reason=finish_reason,
            provider_data=dict(payload.get("provider_data") or {}),
        )


class LLMProviderError(RuntimeError):
    """Structured provider/runtime failure that carries canonical error metadata."""

    def __init__(
        self,
        error: LLMError,
        *,
        diagnostic_id: str | None = None,
        partial_output: bool = False,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(error.message)
        self.error = error
        self.diagnostic_id = diagnostic_id
        self.partial_output = partial_output
        self.diagnostics = dict(diagnostics or {})

    @property
    def category(self) -> ErrorCategory:
        return self.error.category

    @property
    def retryable(self) -> bool:
        return self.error.retryable

    @property
    def retry_after_seconds(self) -> Optional[float]:
        return self.error.retry_after_seconds

    @property
    def status_code(self) -> Optional[int]:
        return self.error.status_code

    @property
    def provider(self) -> Optional[str]:
        return self.error.provider

    @property
    def model(self) -> Optional[str]:
        return self.error.model

    @property
    def finish_reason(self) -> Optional[FinishReason]:
        return self.error.finish_reason


@dataclass
class LLMStreamEvent:
    """Canonical event emitted while assembling one model response."""

    type: StreamEventType
    text: str = ""
    message_type: str = "assistant"
    tool_call: Optional[LLMToolCall] = None
    finish_reason: Optional[FinishReason] = None
    usage: Optional[LLMUsage] = None
    error: Optional[LLMError] = None
    provider_data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResult:
    """Canonical final result shape produced by one provider call."""

    text: str = ""
    reasoning: str = ""
    finish_reason: FinishReason = FinishReason.UNKNOWN
    usage: LLMUsage = field(default_factory=LLMUsage)
    tool_calls: List[LLMToolCall] = field(default_factory=list)
    provider_data: Dict[str, Any] = field(default_factory=dict)


def classify_call_outcome(
    *,
    lifecycle_status: Optional[ProviderRequestStatus],
    error: Optional["LLMError"],
) -> "LLMCallStatus":
    """Classify one provider attempt from its lifecycle status and error.

    Cancellation wins. Any recorded error makes the attempt a failure,
    retryable or not as the error says. A request that ended badly
    (``DISCONNECTED``, ``FAILED``, ``RETRYING``) without a recorded error is
    still a fatal failure. Anything else completed.
    """
    if lifecycle_status is ProviderRequestStatus.CANCELLED:
        return LLMCallStatus.CANCELLED
    if error is not None:
        return (
            LLMCallStatus.RETRYABLE_ERROR
            if error.retryable
            else LLMCallStatus.FATAL_ERROR
        )
    if lifecycle_status in {
        ProviderRequestStatus.DISCONNECTED,
        ProviderRequestStatus.FAILED,
        ProviderRequestStatus.RETRYING,
    }:
        return LLMCallStatus.FATAL_ERROR
    return LLMCallStatus.COMPLETED


@dataclass
class LLMCallResult:
    """Typed attempt result used by Engine/provider loop control."""

    text: str = ""
    status: LLMCallStatus = LLMCallStatus.COMPLETED
    error: Optional[LLMError] = None
    lifecycle: Optional[LLMRequestLifecycle] = None
    completed_event_seen: bool = False
    streamed_assistant_chunks: bool = False
    pending_tool_call: bool = False
    provider_data: Dict[str, Any] = field(default_factory=dict)
    finish_reason: FinishReason = FinishReason.UNKNOWN
    usage: dict[str, Any] = field(default_factory=dict)
    reasoning: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_call_started: bool = False
    diagnostic_id: str | None = None

    @property
    def succeeded(self) -> bool:
        """Return whether this attempt completed successfully."""

        return self.status == LLMCallStatus.COMPLETED


@dataclass
class LLMRequest:
    """Provider-agnostic request shape for completions/streaming."""

    messages: List[Dict[str, Any]]
    max_output_tokens: Optional[int] = None
    temperature: Optional[float] = None
    stream: bool = False
    stream_callback: Optional[StreamCallback] = None
    tools: List[Dict[str, Any]] = field(default_factory=list)
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    provider_options: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ProviderRuntime(Protocol):
    """Minimal runtime interface existing handlers should converge on."""

    provider: str

    async def get_response(
        self,
        messages: List[Dict[str, Any]],
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        stream: bool = False,
        stream_callback: Optional[StreamCallback] = None,
        **kwargs: Any,
    ) -> str: ...

    def count_tokens(self, content: Union[str, List[Any], Dict[str, Any]]) -> int: ...


@runtime_checkable
class UsageReportingRuntime(Protocol):
    """Optional runtime extension for normalized usage access."""

    def get_last_usage(self) -> Dict[str, Any]: ...


@runtime_checkable
class ToolCallRuntime(Protocol):
    """Optional runtime extension for tool-call interrupts."""

    def has_pending_tool_call(self) -> bool: ...

    def get_and_clear_last_tool_call(self) -> Optional[Dict[str, Any]]: ...

    def get_and_clear_pending_tool_calls(self) -> List[Dict[str, Any]]: ...


@runtime_checkable
class ErrorReportingRuntime(Protocol):
    """Optional runtime extension for canonical error reporting."""

    def get_last_error(self) -> Optional[LLMError]: ...


@runtime_checkable
class RequestLifecycleRuntime(Protocol):
    """Optional runtime extension for provider request lifecycle diagnostics."""

    def get_last_request_lifecycle(self) -> Optional[LLMRequestLifecycle]: ...


@runtime_checkable
class ResultMetadataRuntime(Protocol):
    """Optional runtime extension for normalized finish/reasoning state."""

    def get_last_finish_reason(self) -> FinishReason: ...

    def get_last_reasoning(self) -> str: ...


__all__ = [
    "ErrorCategory",
    "ErrorReportingRuntime",
    "FinishReason",
    "LLMCallResult",
    "LLMCallStatus",
    "LLMError",
    "LLMPreparedRequest",
    "LLMProviderCapabilities",
    "LLMProviderError",
    "LLMRequest",
    "LLMRequestLifecycle",
    "LLMResult",
    "LLMStreamEvent",
    "LLMToolCall",
    "LLMUsage",
    "ProviderRequestStatus",
    "classify_call_outcome",
    "next_request_status",
    "ProviderRuntime",
    "RequestLifecycleRuntime",
    "ResultMetadataRuntime",
    "StreamCallback",
    "StreamEventType",
    "ToolCallRuntime",
    "UsageReportingRuntime",
    "stable_payload_hash",
]
