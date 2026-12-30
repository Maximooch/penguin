import asyncio
import base64
import io
import logging
import os
import time
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from typing import Any, Callable, Dict, List, Optional, Union

import httpx

# TODO: decouple litellm from api_client. # Been done for quite a while.
# TODO: greatly simplify api_client while maintaining full functionality
# TODO: add streaming support # Done for quite a while.
# TODO: add support for images, files, audio, and video
# Lazy import litellm to avoid 1+ second import time overhead
# from litellm import acompletion, completion, token_counter, cost_per_token, completion_cost
from PIL import Image  # type: ignore

from penguin.constants import get_default_max_history_tokens
from penguin.prompt.inspection import begin_observation
from penguin.prompt.workspace import add_workspace_context
from penguin.utils.callbacks import adapt_stream_callback

from .adapters import get_adapter  # Keep for native preference
from .contracts import (
    ErrorCategory,
    FinishReason,
    LLMCallResult,
    LLMCallStatus,
    LLMError,
    LLMPreparedRequest,
    LLMProviderCapabilities,
    LLMProviderError,
    LLMRequestLifecycle,
    ProviderRequestStatus,
    classify_call_outcome,
)
from .litellm_support import load_litellm_gateway_class, load_litellm_module
from .model_config import ModelConfig
from .provider_limiter import scheduled_provider_request
from .provider_registry import ProviderRegistry
from .provider_transform import build_llm_error, extract_retry_after_seconds
from .providers.link.context import LinkInferenceContext
from .request_state import RequestStateOwner, scoped_request

# Lazy import gateways to avoid import overhead
# from .litellm_gateway import LiteLLMGateway
# from .openrouter_gateway import OpenRouterGateway
# from penguin.llm.provider_adapters import get_provider_adapter # Seems unused

logger = logging.getLogger(__name__)


def _log_error(message: str, *args: Any, exc_info: bool = False) -> None:
    logger.error(message, *args, exc_info=exc_info)
    uvicorn_logger = logging.getLogger("uvicorn.error")
    if uvicorn_logger is not logger:
        uvicorn_logger.error(message, *args, exc_info=exc_info)


# ==============================================================================
# Connection Pool Management for Parallel LLM Calls
# ==============================================================================


# TODO: review max_keepalive_connections and max_connections defaults based on expected concurrency and provider limits.
# These seem like magic numbers and might need tuning based on real-world usage patterns and provider guidelines.
# Much less configurable than the old connection pool, but also much simpler. We can always add more config options later if needed.
class ConnectionPoolConfig:
    """Configuration for HTTP connection pools."""

    def __init__(
        self,
        max_keepalive_connections: int = 20,
        max_connections: int = 100,
        keepalive_expiry: float = 30.0,
        connect_timeout: float = 10.0,
        read_timeout: Optional[float] = None,
        write_timeout: float = 10.0,
        pool_timeout: float = 10.0,
    ):
        self.max_keepalive_connections = max_keepalive_connections
        self.max_connections = max_connections
        self.keepalive_expiry = keepalive_expiry
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.pool_timeout = pool_timeout

    def to_limits(self) -> httpx.Limits:
        return httpx.Limits(
            max_keepalive_connections=self.max_keepalive_connections,
            max_connections=self.max_connections,
            keepalive_expiry=self.keepalive_expiry,
        )

    def to_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            timeout=None,
            connect=self.connect_timeout,
            read=self.read_timeout,
            write=self.write_timeout,
            pool=self.pool_timeout,
        )


class ConnectionPoolManager:
    """Manages shared HTTP connection pools per provider/base_url.

    Singleton pattern ensures connection reuse across all LLM clients.
    This enables efficient parallel LLM calls by reusing connections.

    Usage:
        # Get the global pool instance
        pool = ConnectionPoolManager.get_instance()

        # Get a pooled client for a specific base URL
        client = await pool.get_client("https://openrouter.ai/api/v1")

        # Or use the context manager
        async with pool.client_context("https://openrouter.ai/api/v1") as client:
            response = await client.post(url, json=payload)

        # On shutdown, close all pools
        await pool.close_all()
    """

    _instance: Optional["ConnectionPoolManager"] = None
    _lock: asyncio.Lock = asyncio.Lock()

    @classmethod
    def get_instance(
        cls, config: Optional[ConnectionPoolConfig] = None
    ) -> "ConnectionPoolManager":
        """Get the singleton instance (sync accessor).

        Args:
            config: Optional configuration for new instances

        Returns:
            The global ConnectionPoolManager instance
        """
        from penguin.core_runtime.isolation import scoped_service
        scoped = scoped_service("connection_pool", lambda: cls(config))
        if scoped is not None:
            return scoped
        if cls._instance is None:
            cls._instance = cls(config or ConnectionPoolConfig())
        return cls._instance

    @classmethod
    async def get_instance_async(
        cls, config: Optional[ConnectionPoolConfig] = None
    ) -> "ConnectionPoolManager":
        """Get the singleton instance (async accessor with lock).

        Args:
            config: Optional configuration for new instances

        Returns:
            The global ConnectionPoolManager instance
        """
        from penguin.core_runtime.isolation import scoped_service
        scoped = scoped_service("connection_pool", lambda: cls(config))
        if scoped is not None:
            return scoped
        if cls._instance is None:
            async with cls._lock:
                if cls._instance is None:
                    cls._instance = cls(config or ConnectionPoolConfig())
        return cls._instance

    def __init__(self, config: Optional[ConnectionPoolConfig] = None):
        """Initialize the connection pool manager.

        Args:
            config: Configuration for pool limits and timeouts
        """
        self._config = config or ConnectionPoolConfig()
        self._clients: Dict[str, httpx.AsyncClient] = {}
        self._client_locks: Dict[str, asyncio.Lock] = {}

    async def get_client(self, base_url: str) -> httpx.AsyncClient:
        """Get or create a pooled client for the given base URL.

        Args:
            base_url: The base URL for the API (e.g., "https://openrouter.ai/api/v1")

        Returns:
            Shared AsyncClient with connection pooling
        """
        if base_url not in self._clients:
            # Create lock for this base_url if needed
            if base_url not in self._client_locks:
                self._client_locks[base_url] = asyncio.Lock()

            async with self._client_locks[base_url]:
                # Double-check after acquiring lock
                if base_url not in self._clients:
                    self._clients[base_url] = httpx.AsyncClient(
                        limits=self._config.to_limits(),
                        timeout=self._config.to_timeout(),
                    )
                    logger.info(f"Created connection pool for {base_url}")

        return self._clients[base_url]

    @asynccontextmanager
    async def client_context(self, base_url: str):
        """Context manager for using a pooled client.

        Unlike the per-request pattern, this reuses connections:

        Old (inefficient):
            async with httpx.AsyncClient() as client:
                response = await client.post(...)

        New (connection pooling):
            pool = ConnectionPoolManager.get_instance()
            async with pool.client_context(base_url) as client:
                response = await client.post(...)

        Args:
            base_url: The base URL for the API

        Yields:
            Shared AsyncClient instance
        """
        client = await self.get_client(base_url)
        try:
            yield client
        except httpx.PoolTimeout:
            logger.warning(
                f"Connection pool timeout for {base_url}, request may be delayed"
            )
            raise

    async def close_all(self) -> None:
        """Close all pooled clients. Call during shutdown.

        The clients leave the pool before any is closed, so ``get_client``
        never returns a closing client, and a client created while this runs
        stays in the pool for the next ``close_all``.
        """
        clients, self._clients = self._clients, {}
        for base_url, client in clients.items():
            try:
                await client.aclose()
                logger.info(f"Closed connection pool for {base_url}")
            except Exception as e:
                logger.warning(f"Error closing client for {base_url}: {e}")

    def get_stats(self) -> Dict[str, Dict]:
        """Get connection pool statistics for monitoring.

        Returns:
            Dict mapping base_url to pool stats
        """
        stats = {}
        for base_url in self._clients:
            stats[base_url] = {
                "active": True,
                "limits": {
                    "max_keepalive": self._config.max_keepalive_connections,
                    "max_connections": self._config.max_connections,
                },
            }
        return stats


def load_config() -> Dict[str, Any]:
    """Load Penguin config using central resolver, with safe fallback.

    Delegates to penguin.config.load_config, which already checks:
    - PENGUIN_CONFIG_PATH
    - ~/.config/penguin/config.yml (or platform equivalent)
    - dev/repo defaults
    Returns an empty dict on failure instead of raising during import.
    """
    try:
        from penguin.config import load_config as core_load_config

        data = core_load_config()
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"api_client.load_config fallback: {e}")
        return {}


# Load the model configurations from the config file
MODEL_CONFIGS = load_config().get("model_configs", {})


class APIClient(RequestStateOwner):
    """
    A client for interacting with various AI model APIs, routing requests
    to either a native adapter or the LiteLLM gateway based on configuration.

    Attributes:
        model_config (ModelConfig): Configuration for the AI model.
        system_prompt (str): The system prompt to be sent with each request.
        client_handler (Any): The actual handler instance (native adapter or LiteLLMGateway).
        logger (logging.Logger): Logger for this class.
    """

    def __init__(
        self,
        model_config: ModelConfig,
        *,
        base_url: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        link_context: Optional[LinkInferenceContext] = None,
    ):
        """
        Initialize the APIClient.

        Args:
            model_config (ModelConfig): Configuration for the AI model, including
                                        the 'client_preference'.
        """
        self.system_prompt = None
        self.logger = logging.getLogger(__name__)
        self.client_handler = None  # Will be set based on preference
        self._base_url = base_url
        self._extra_headers = dict(extra_headers or {})
        self._link_context = link_context
        self.provider_registry = ProviderRegistry(
            native_adapter_factory=get_adapter,
            litellm_gateway_loader=load_litellm_gateway_class,
        )

        self.logger.info(
            f"Initializing APIClient for model: {model_config.model}, "
            f"Provider: {model_config.provider}, "
            f"Preference: {model_config.client_preference}"
        )

        # --- Instantiate the correct handler via the shared registry ---
        try:
            self.model_config, self.client_handler = (
                self.provider_registry.resolve_handler(
                    model_config,
                    base_url=self._base_url,
                    extra_headers=self._extra_headers,
                    link_context=self._link_context,
                )
            )
            self.logger.info(
                "Using %s for %s (provider=%s, preference=%s)",
                type(self.client_handler).__name__,
                model_config.model,
                model_config.provider,
                model_config.client_preference,
            )
        except RuntimeError as e:
            self.logger.error("Provider handler unavailable: %s", e)
            raise RuntimeError(str(e)) from e
        except Exception as e:
            self.logger.error(
                "Failed to initialize provider handler for %s/%s: %s",
                model_config.provider,
                model_config.model,
                e,
                exc_info=True,
            )
            raise ValueError(f"Could not initialize provider handler: {e}") from e

        # Common properties (potentially less relevant now?)
        self.max_history_tokens = (
            self.model_config.max_history_tokens or get_default_max_history_tokens()
        )

    def set_system_prompt(self, prompt: str) -> None:
        """Set the system prompt."""
        self.system_prompt = prompt
        # TODO: How to pass system prompt?
        # Native adapters might have specific methods.
        # LiteLLM expects it in the messages list.
        # We might need to handle this within get_response based on handler type.
        self.logger.debug(f"System prompt set. Length: {len(prompt)}")
        # Commenting out assistant-specific update for now
        # if self.model_config.use_assistants_api and hasattr(self.client_handler, 'assistant_manager'):
        #     self.client_handler.assistant_manager.update_system_prompt(prompt)

    def _prepare_messages_with_system_prompt(
        self, messages: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Inject the system prompt while preserving other system‑role
        messages (e.g. action results, iteration markers).
        """
        from penguin.prompt.request import request_system_prompt

        prompt = request_system_prompt(self)
        if not prompt:
            return messages[:]  # nothing to do

        # A user row with matching text is still user input. Keep exactly one
        # authoritative system prompt, including for a system-only packet.
        return [
            {"role": "system", "content": prompt},
            *(
                message
                for message in messages
                if message.get("role") != "system"
                or message.get("content") != prompt
            ),
        ]

    def _extract_diagnostic_id(self, message: str) -> Optional[str]:
        marker = "diag_id="
        start = message.find(marker)
        if start < 0:
            return None

        raw = message[start + len(marker) :]
        chars: List[str] = []
        for char in raw:
            if char.isalnum() or char in {"_", "-"}:
                chars.append(char)
                continue
            break

        value = "".join(chars).strip()
        return value[:64] or None

    def _classify_handler_exception(self, error: Exception) -> str:
        if isinstance(error, LLMProviderError):
            return error.category.value
        if isinstance(
            error, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)
        ):
            return "timeout"
        if isinstance(error, httpx.HTTPError):
            return "network"

        detail = str(error).lower()
        if "reauth required" in detail or "missing access token" in detail:
            return "auth"
        if "access token expired" in detail:
            return "auth"
        if "status=401" in detail or "status=403" in detail:
            return "auth"
        if "status=400" in detail or "status=404" in detail or "status=422" in detail:
            return "upstream_request"
        if "error code: 400" in detail:
            return "upstream_request"
        if "maximum context length" in detail or "requested about" in detail:
            return "upstream_request"
        if (
            "status=402" in detail
            or "insufficient_quota" in detail
            or "insufficient credits" in detail
        ):
            return "billing"
        if "status=429" in detail:
            return "rate_limit"
        if any(
            f"status={code}" in detail
            for code in (500, 502, 503, 520, 521, 523, 525, 526, 527, 529)
        ):
            return "upstream_unavailable"
        if (
            "request_timeout" in detail
            or "stream_timeout" in detail
            or any(f"status={code}" in detail for code in (408, 504, 522, 524))
        ):
            return "timeout"
        return "runtime"

    def _coerce_handler_error(self, error: Exception) -> LLMError:
        if isinstance(error, LLMProviderError):
            return error.error

        response = getattr(error, "response", None)
        status = getattr(error, "status_code", None) or getattr(
            response, "status_code", None
        )
        return build_llm_error(
            message=str(error) or type(error).__name__,
            provider=getattr(self.model_config, "provider", None),
            model=getattr(self.model_config, "model", None),
            status_code=status,
            retry_after_seconds=extract_retry_after_seconds(response),
            category=None if status else self._classify_handler_exception(error),
        )

    def _get_handler_error(self) -> Optional[LLMError]:
        handler = getattr(self, "client_handler", None)
        getter = getattr(handler, "get_last_error", None)
        if not callable(getter):
            return None
        try:
            error = getter()
        except Exception:
            self.logger.debug("Failed to get handler error", exc_info=True)
            return None
        return error if isinstance(error, LLMError) else None

    def get_last_error(self) -> Optional[LLMError]:
        """Return canonical error metadata from the latest request."""

        if not isinstance(self._response.error, LLMError):
            return None
        return self._response.error

    def get_last_request_lifecycle(self) -> Optional[LLMRequestLifecycle]:
        """Return lifecycle metadata from the latest provider request."""

        handler = getattr(self, "client_handler", None)
        getter = getattr(handler, "get_last_request_lifecycle", None)
        if callable(getter):
            try:
                lifecycle = getter()
            except Exception:
                self.logger.debug("Failed to get handler lifecycle", exc_info=True)
            else:
                if isinstance(lifecycle, LLMRequestLifecycle):
                    return lifecycle
        return self._response.lifecycle

    def get_last_response_result(self) -> Optional[LLMCallResult]:
        """Return the latest typed provider attempt result."""

        if not isinstance(self._response.result, LLMCallResult):
            return None
        return self._response.result

    def _handler_has_pending_tool_call(self) -> bool:
        handler = getattr(self, "client_handler", None)
        getter = getattr(handler, "has_pending_tool_call", None)
        if not callable(getter):
            return False
        try:
            return bool(getter())
        except Exception:
            self.logger.debug("Failed to inspect handler pending tool call")
            return False

    def _build_response_result(
        self,
        *,
        text: Optional[str],
        error: Optional[LLMError] = None,
        provider_data: Optional[Dict[str, Any]] = None,
    ) -> LLMCallResult:
        lifecycle = self.get_last_request_lifecycle()
        completed_event_seen = (
            isinstance(lifecycle, LLMRequestLifecycle)
            and lifecycle.status == ProviderRequestStatus.COMPLETED
            and (not lifecycle.stream or lifecycle.terminal_event is not None)
        )
        resolved_error = error
        if resolved_error is None and isinstance(lifecycle, LLMRequestLifecycle):
            resolved_error = lifecycle.error

        status = classify_call_outcome(
            lifecycle_status=lifecycle.status
            if isinstance(lifecycle, LLMRequestLifecycle)
            else None,
            error=resolved_error,
        )

        handler = self.client_handler
        attempt = handler._response if isinstance(handler, RequestStateOwner) else None
        metadata = dict(provider_data or {})
        if status is not LLMCallStatus.COMPLETED and resolved_error is None:
            resolved_error = build_llm_error(
                message="Provider request did not complete",
                provider=self.model_config.provider,
                model=self.model_config.model,
                retryable=False,
            )
        if attempt is not None and not resolved_error:
            details = attempt.provider_data.get("reasoning_details")
            if details:
                metadata["reasoning_details"] = deepcopy(details)
        return LLMCallResult(
            text="" if resolved_error else str(text or ""),
            usage=dict(attempt.usage) if attempt else {},
            tool_call_started=bool(attempt and attempt.tools.observed),
            finish_reason=(
                attempt.finish_reason
                if attempt
                else (lifecycle.finish_reason if lifecycle else None) or FinishReason.UNKNOWN
            ),
            reasoning=attempt.reasoning if attempt else "",
            tool_calls=handler.snapshot_tool_calls() if attempt and not resolved_error else [],
            status=status,
            error=resolved_error,
            lifecycle=lifecycle,
            completed_event_seen=completed_event_seen,
            pending_tool_call=self._handler_has_pending_tool_call(),
            provider_data=metadata,
        )

    def get_provider_capabilities(self) -> LLMProviderCapabilities:
        """Return provider/model capabilities from the active handler."""

        handler = getattr(self, "client_handler", None)
        getter = getattr(handler, "get_capabilities", None)
        if callable(getter):
            try:
                capabilities = getter()
            except Exception:
                self.logger.debug(
                    "Failed to get handler capabilities",
                    exc_info=True,
                )
            else:
                if isinstance(capabilities, LLMProviderCapabilities):
                    return capabilities

        return LLMProviderCapabilities(
            provider=str(getattr(self.model_config, "provider", "") or ""),
            model=str(getattr(self.model_config, "model", "") or ""),
            streaming=bool(getattr(self.model_config, "streaming_enabled", True)),
            max_context_tokens=getattr(
                self.model_config,
                "max_context_window_tokens",
                None,
            ),
            max_output_tokens=getattr(self.model_config, "max_output_tokens", None),
        )

    async def prepare_request(
        self,
        messages: List[Dict[str, Any]],
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        stream: Optional[bool] = None,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        """Prepare the provider-native request without sending network traffic."""

        if not self.client_handler:
            raise RuntimeError("APIClient handler not initialized.")

        legacy_max_tokens = kwargs.pop("max_tokens", None)
        if max_output_tokens is None and legacy_max_tokens is not None:
            max_output_tokens = legacy_max_tokens

        use_streaming = (
            stream if stream is not None else self.model_config.streaming_enabled
        )
        prepared_messages = add_workspace_context(
            self, self._prepare_messages_with_system_prompt(messages)
        )
        preparer = getattr(self.client_handler, "prepare_request", None)
        if not callable(preparer):
            raise RuntimeError(
                f"Handler {type(self.client_handler).__name__} does not support "
                "request preparation"
            )

        prepared = preparer(
            messages=prepared_messages,
            max_output_tokens=max_output_tokens or self.model_config.max_output_tokens,
            temperature=temperature
            if temperature is not None
            else self.model_config.temperature,
            stream=bool(use_streaming),
            **kwargs,
        )
        if asyncio.iscoroutine(prepared):
            prepared = await prepared
        if not isinstance(prepared, LLMPreparedRequest):
            raise RuntimeError(
                f"Handler {type(self.client_handler).__name__} returned invalid "
                "prepared request"
            )
        return prepared

    def get_reasoning_debug_snapshot(self) -> Dict[str, Any]:
        """Return handler-provided reasoning debug details when available."""

        handler = getattr(self, "client_handler", None)
        getter = getattr(handler, "get_reasoning_debug_snapshot", None)
        if callable(getter):
            try:
                snapshot = getter()
            except Exception:
                self.logger.debug(
                    "Failed to get handler reasoning debug snapshot", exc_info=True
                )
                return {}
            if isinstance(snapshot, dict):
                return dict(snapshot)
        return {}

    def _format_user_error_message(self, *, error: LLMError, diag_id: str) -> str:
        category = error.category.value
        provider_detail = ""
        if isinstance(error.provider_data, dict):
            raw_detail = error.provider_data.get("detail")
            if isinstance(raw_detail, str):
                provider_detail = raw_detail.lower()

        if category == ErrorCategory.AUTH.value:
            reason = "Provider authentication failed. Reconnect and retry"
        elif category == ErrorCategory.BILLING.value:
            reason = "Provider quota exhausted. Add credits or check the spending limit"
        elif error.finish_reason is FinishReason.LENGTH:
            reason = "Response truncated at the output token limit"
        elif category == ErrorCategory.TIMEOUT.value:
            reason = "LLM request timed out"
        elif category == ErrorCategory.NETWORK.value:
            reason = "LLM network request failed"
        elif category in {"upstream_request", ErrorCategory.BAD_REQUEST.value}:
            if (
                "not supported" in provider_detail
                and "codex with a chatgpt account" in provider_detail
            ):
                reason = (
                    "Selected model is not available through ChatGPT-backed Codex auth"
                )
            else:
                reason = (
                    "LLM upstream rejected the request, likely due to context "
                    "or output token limits"
                )
        elif category == ErrorCategory.RATE_LIMIT.value:
            reason = "LLM upstream rate-limited this request"
        elif category in {
            "upstream_unavailable",
            ErrorCategory.PROVIDER_UNAVAILABLE.value,
        }:
            reason = "LLM upstream is unavailable"
        else:
            reason = "LLM request failed"

        delay = extract_retry_after_seconds(
            {"retry_after_seconds": error.retry_after_seconds}
        )
        if delay:
            reason = f"{reason}. Retry after {delay:g}s"

        return f"Error: {reason}. Diagnostic ID: {diag_id}."

    async def get_response(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool | None = None,
        stream_callback: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> str:
        """Compatibility text interface. Engine uses get_response_result directly."""
        result = await self.get_response_result(
            messages,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            stream_callback=stream_callback,
            **kwargs,
        )
        if result.error is not None:
            return self._format_user_error_message(
                error=result.error,
                diag_id=result.diagnostic_id or f"llm_{os.urandom(5).hex()}",
            )
        return result.text

    def _output_allowance(
        self, messages: list[dict[str, Any]], requested: int | None
    ) -> int | None:
        """Clamp only an explicit output allowance to available context."""
        allowance = requested or self.model_config.max_output_tokens
        try:
            estimate = self.count_tokens(messages)
        except Exception:
            self.logger.warning("Could not estimate request tokens", exc_info=True)
            return allowance
        if not isinstance(estimate, int):
            return allowance
        history_limit = getattr(self, "max_history_tokens", None)
        if history_limit and estimate > history_limit * 0.95:
            self.logger.warning(
                "Prepared request near history limit: tokens=%s limit=%s",
                estimate,
                history_limit,
            )
        try:
            limit = int(getattr(self.model_config, "max_context_window_tokens", 0))
        except (TypeError, ValueError, OverflowError):
            return allowance
        if limit <= 0 or estimate <= 0 or allowance is None:
            return allowance
        return min(allowance, max(1, limit - estimate - 512))

    @scoped_request
    @scheduled_provider_request
    async def get_response_result(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool | None = None,
        stream_callback: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> LLMCallResult:
        """Return one canonical attempt without putting diagnostics into text."""
        handler = self.client_handler
        if not handler:
            raise RuntimeError("APIClient handler not initialized.")
        legacy_max_tokens = kwargs.pop("max_tokens", None)
        if max_output_tokens is None:
            max_output_tokens = legacy_max_tokens
        if stream is None:
            stream = self.model_config.streaming_enabled
        prepared_messages = add_workspace_context(
            self, self._prepare_messages_with_system_prompt(messages)
        )
        allowance = self._output_allowance(prepared_messages, max_output_tokens)
        callback = adapt_stream_callback(stream_callback) if stream else None
        visible = False
        fallback = None
        if not callable(getattr(handler, "get_last_request_lifecycle", None)):
            now = time.time()
            fallback = LLMRequestLifecycle(
                request_id=f"llm-{os.urandom(16).hex()}",
                provider=self.model_config.provider,
                model=self.model_config.model,
                status=ProviderRequestStatus.RUNNING,
                stream=bool(stream),
                started_at=now,
                last_event_at=now,
            )
            self._response.lifecycle = fallback

        async def collect(chunk: str, message_type: str = "assistant") -> None:
            nonlocal visible
            if fallback is not None:
                fallback.advance(
                    ProviderRequestStatus.STREAMING, event_type=message_type
                )
            if chunk and message_type == "assistant":
                visible = True
            if callback is not None:
                await callback(chunk, message_type)

        scope = (
            handler.independent_request()
            if isinstance(handler, RequestStateOwner)
            else nullcontext()
        )
        with scope:
            observation = begin_observation(
                self, prepared_messages, kwargs.get("tools"), streaming=stream
            )
            try:
                text = await handler.get_response(
                    messages=prepared_messages,
                    max_output_tokens=allowance,
                    temperature=temperature
                    if temperature is not None
                    else self.model_config.temperature,
                    stream=stream,
                    stream_callback=collect if callback is not None else None,
                    **kwargs,
                )
                error = self._get_handler_error()
            except asyncio.CancelledError:
                # Preserve the terminal state for cleanup without converting
                # cancellation into a retryable result or a normal response.
                error = self._get_handler_error() or build_llm_error(
                    message="Provider request cancelled",
                    provider=self.model_config.provider,
                    model=self.model_config.model,
                    category=ErrorCategory.RUNTIME,
                    retryable=False,
                )
                if fallback is not None:
                    fallback.advance(ProviderRequestStatus.CANCELLED, error=error)
                result = self._build_response_result(text="", error=error)
                result.status = LLMCallStatus.CANCELLED
                result.streamed_assistant_chunks = visible
                self._response.error = error
                self._response.result = result
                if observation:
                    observation.finish(result)
                raise
            except Exception as exc:
                error = self._get_handler_error() or self._coerce_handler_error(exc)
                text = ""
            if fallback is not None:
                finish_reason = (
                    handler._response.finish_reason
                    if isinstance(handler, RequestStateOwner)
                    else FinishReason.UNKNOWN
                )
                if error is None and not stream:
                    fallback.terminal_event = "completion"
                fallback.finish(error=error, finish_reason=finish_reason)
            result = self._build_response_result(
                text=text,
                error=error,
                provider_data={"max_output_tokens": allowance}
                if isinstance(allowance, int)
                else None,
            )
            result.streamed_assistant_chunks = visible
            if result.error is not None:
                result.diagnostic_id = (
                    self._extract_diagnostic_id(result.error.message)
                    or f"llm_{os.urandom(5).hex()}"
                )
                _log_error(
                    "llm.handler.failure diag_id=%s category=%s handler=%s "
                    "provider=%s model=%s status=%s",
                    result.diagnostic_id,
                    result.error.category.value,
                    type(handler).__name__,
                    self.model_config.provider,
                    self.model_config.model,
                    result.error.status_code,
                )
            self._response.error = result.error
            self._response.result = result
            if observation:
                observation.finish(result)
            return result

    def count_tokens(self, content: Union[str, List, Dict]) -> int:
        """
        Count tokens for content, using the chosen client handler.

        Args:
            content: Text or structured content to count tokens for

        Returns:
            Token count as integer
        """
        if not self.client_handler:
            self.logger.error("Cannot count tokens, client handler not initialized.")
            return len(str(content)) // 4  # Very rough fallback

        if not self.model_config.enable_token_counting:
            self.logger.debug("Token counting disabled in ModelConfig.")
            return 0

        if hasattr(self.client_handler, "count_tokens"):
            try:
                # Use the handler's count_tokens method
                return self.client_handler.count_tokens(content)
            except Exception as e:
                self.logger.warning(
                    f"Token counting failed using {type(self.client_handler).__name__}: {e}"
                )
                # Fallback to LiteLLM's generic counter if handler fails?
                try:
                    logger.info(
                        f"Falling back to LiteLLM generic token counter for model {self.model_config.model}"
                    )
                    token_counter = load_litellm_module(
                        "LiteLLM token counting fallback"
                    ).token_counter
                    # Ensure model name is suitable for LiteLLM counter
                    model_for_counting = self.model_config.model
                    if isinstance(content, str):
                        return token_counter(model=model_for_counting, text=content)
                    elif isinstance(content, list):
                        # Assume OpenAI message format for LiteLLM counter
                        return token_counter(model=model_for_counting, messages=content)
                    else:
                        return len(str(content)) // 4  # Rough fallback
                except Exception as litellm_e:
                    self.logger.error(
                        f"LiteLLM generic token counter also failed: {litellm_e}"
                    )
                    return len(str(content)) // 4  # Final rough fallback
        else:
            self.logger.warning(
                f"Client handler {type(self.client_handler).__name__} does not implement count_tokens."
            )
            # Fallback to LiteLLM generic counter?
            try:
                logger.info(
                    f"Falling back to LiteLLM generic token counter for model {self.model_config.model}"
                )
                token_counter = load_litellm_module(
                    "LiteLLM token counting fallback"
                ).token_counter
                model_for_counting = self.model_config.model
                if isinstance(content, str):
                    return token_counter(model=model_for_counting, text=content)
                elif isinstance(content, list):
                    return token_counter(model=model_for_counting, messages=content)
                else:
                    return len(str(content)) // 4
            except Exception as litellm_e:
                self.logger.error(
                    f"LiteLLM generic token counter also failed: {litellm_e}"
                )
                return len(str(content)) // 4

    def _truncate_history(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Truncate the conversation history to fit within the maximum token limit,
        using the handler's token counting method.
        """
        total_tokens = 0
        truncated_messages = []
        # Ensure system prompt is preserved if present (should be first)
        system_msg = None
        processed_messages = messages[:]  # Copy
        if processed_messages and processed_messages[0].get("role") == "system":
            system_msg = processed_messages.pop(0)
            # Count system prompt tokens separately
            system_tokens = (
                self.count_tokens(system_msg["content"]) if system_msg else 0
            )
            total_tokens += system_tokens

        # Iterate through remaining messages in reverse
        for message in reversed(processed_messages):
            # Count tokens for the current message
            message_tokens = self.count_tokens(
                message
            )  # Use the central count_tokens method

            if total_tokens + message_tokens > self.max_history_tokens:
                self.logger.warning(
                    f"Truncating history: Limit {self.max_history_tokens}, "
                    f"Current total {total_tokens}, "
                    f"Next msg tokens {message_tokens}. Stopping."
                )
                break
            total_tokens += message_tokens
            truncated_messages.insert(0, message)  # Add to the beginning

        # Re-add system prompt if it existed
        if system_msg:
            truncated_messages.insert(0, system_msg)

        num_truncated = len(messages) - len(truncated_messages)
        if num_truncated > 0:
            self.logger.info(
                f"Truncated {num_truncated} messages from history. "
                f"Final token count (approx): {total_tokens}"
            )

        return truncated_messages

    def encode_image_to_base64(self, image_path: str) -> str:
        """
        Encode an image file to a base64 string. (Moved to gateway, keep here for compatibility?)
        This might only be relevant for native adapters that don't handle it.
        LiteLLM gateway handles encoding internally. Let's keep it for now.
        """
        # ... (encode_image_to_base64 remains the same) ...
        try:
            with Image.open(image_path) as img:
                max_size = (1024, 1024)
                resampling_namespace = getattr(Image, "Resampling", Image)
                img.thumbnail(
                    max_size,
                    getattr(Image, "LANCZOS", getattr(resampling_namespace, "LANCZOS")),
                )
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img_byte_arr = io.BytesIO()
                img.save(img_byte_arr, format="JPEG")
                return base64.b64encode(img_byte_arr.getvalue()).decode("utf-8")
        except Exception as e:
            self.logger.error(f"Error encoding image {image_path}: {str(e)}")
            return f"Error encoding image: {str(e)}"

    def reset(self):
        """Reset the client state (primarily the system prompt)."""
        # self.messages = [] # History is managed by the caller (e.g., Core)
        # Resetting the handler might be complex, just clear the prompt for now
        self.system_prompt = None
        self.logger.info("APIClient state reset (system prompt cleared).")
        # Re-applying system prompt might require calling set_system_prompt again by caller
