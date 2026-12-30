import asyncio
import json
import logging
import os
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from penguin.constants import get_default_max_history_tokens
from penguin.llm.local_endpoint import LOCAL_PROVIDERS, resolve_local_selector
from penguin.llm.reasoning_variants import (
    is_openai_astra_63,
    model_reasoning_levels,
    reasoning_effort_from_metadata,
)
from penguin.llm.responses_capabilities import (
    Verbosity,
    normalize_verbosity,
    responses_capabilities,
)

logger = logging.getLogger(__name__)


CONTEXT_WINDOW_SAFETY_FRACTION = max(
    min(float(os.getenv("PENGUIN_CONTEXT_SAFETY_FRACTION", "0.85")), 0.95),
    0.5,
)
OPENAI_SERVICE_TIERS = frozenset({"auto", "default", "flex", "priority", "ultrafast"})
SUSPICIOUS_MAX_OUTPUT_RATIO = 0.8


def _token_limit(name: str, alias: str) -> int | None:
    """Read a canonical integer limit with a deprecated compatibility fallback."""
    raw = os.getenv(name)
    if not raw:
        raw = os.getenv(alias)
        if raw:
            warnings.warn(
                f"{alias} is deprecated. Use {name} instead.",
                DeprecationWarning,
                stacklevel=3,
            )
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _output_limit() -> int | None:
    return _token_limit("PENGUIN_MAX_OUTPUT_TOKENS", "PENGUIN_MAX_TOKENS")


def _context_limit() -> int | None:
    return _token_limit("PENGUIN_MAX_CONTEXT_WINDOW_TOKENS", "PENGUIN_CONTEXT_WINDOW")


def safe_context_window(context_length: Optional[int]) -> Optional[int]:
    """Return a buffered context window to leave headroom for prompts/responses."""
    if context_length is None or context_length <= 0:
        return None
    return max(int(context_length * CONTEXT_WINDOW_SAFETY_FRACTION), 1)


def normalize_openai_service_tier(value: Any) -> Optional[str]:
    """Return a valid OpenAI service tier value, or None when unset/invalid."""
    if value is None:
        return None
    service_tier = str(value).strip().lower()
    if not service_tier:
        return None
    if service_tier not in OPENAI_SERVICE_TIERS:
        logger.warning(
            "Ignoring unsupported OpenAI service_tier=%r; expected one of %s",
            value,
            ", ".join(sorted(OPENAI_SERVICE_TIERS)),
        )
        return None
    return service_tier


@dataclass
class ModelConfig:
    """Configuration for a model."""

    model: str
    provider: str
    client_preference: Literal["native", "litellm", "openrouter", "link"] = "openrouter"
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    api_version: Optional[str] = None
    # Max tokens the model may generate in a single response (output cap).
    max_output_tokens: Optional[int] = None
    # Model context window size (input capacity) in tokens, before safety buffer.
    max_context_window_tokens: Optional[int] = None
    max_history_tokens: Optional[int] = None
    temperature: float = 0.7
    use_assistants_api: bool = False
    streaming_enabled: bool = False
    enable_token_counting: bool = True
    vision_enabled: Optional[bool] = None
    native_tools: Optional[bool] = None

    # Responses API / streaming interrupt controls
    use_responses_api: bool = False
    interrupt_on_action: bool = True
    interrupt_on_tool_call: bool = False
    service_tier: Optional[Literal["auto", "default", "flex", "priority", "ultrafast"]] = None

    # Reasoning tokens support
    reasoning_enabled: Optional[bool] = None
    reasoning_effort: Optional[str] = None
    reasoning_max_tokens: Optional[int] = None
    reasoning_exclude: bool = False
    supports_reasoning: Optional[bool] = None
    supported_reasoning_levels: Optional[list[str]] = None
    _reasoning_enabled_explicit: bool = field(init=False, repr=False, default=False)
    _reasoning_effort_explicit: bool = field(init=False, repr=False, default=False)
    _reasoning_max_tokens_explicit: bool = field(init=False, repr=False, default=False)

    # OpenRouter debug mode - echoes upstream request body (development only)
    debug_upstream: bool = False

    # OpenAI Responses options are scoped to this model, never provider-wide.
    supports_reasoning_summaries: bool | None = None
    supports_parallel_tool_calls: bool | None = None
    supports_verbosity: bool | None = None
    default_verbosity: Verbosity | None = None
    verbosity: Verbosity | None = None

    def __post_init__(self):
        self._reasoning_enabled_explicit = self.reasoning_enabled is not None
        self._reasoning_effort_explicit = self.reasoning_effort is not None
        self._reasoning_max_tokens_explicit = self.reasoning_max_tokens is not None
        if self.reasoning_enabled is None:
            self.reasoning_enabled = (
                self.provider == "openai"
                and is_openai_astra_63(self.model)
                and self.reasoning_effort == "persistent"
            )
        self.service_tier = normalize_openai_service_tier(self.service_tier)
        self.verbosity = normalize_verbosity(self.verbosity)
        self.default_verbosity = normalize_verbosity(self.default_verbosity)
        model_lower = self.model.lower()
        provider_lower = self.provider.lower()
        is_modal_kimi_k3 = (
            provider_lower == "modal"
            and ("kimi-k3" in model_lower or "kimi_k3" in model_lower)
        )
        is_runinfra_deepseek_v4 = (
            provider_lower == "runinfra" and "deepseek-v4" in model_lower
        )
        if self.native_tools is None and (is_modal_kimi_k3 or is_runinfra_deepseek_v4):
            self.native_tools = True
        if self.supported_reasoning_levels is None and is_runinfra_deepseek_v4:
            self.supported_reasoning_levels = ["low", "medium", "high"]
        if self.supported_reasoning_levels is None and is_modal_kimi_k3:
            self.supported_reasoning_levels = ["low", "high", "max"]

        if provider_lower in LOCAL_PROVIDERS:
            # A local selection cannot inherit the global OpenRouter preference,
            # OpenAI-compatible flags or an ambient cloud API key.
            self.client_preference = "native"
            self.api_key = None
            self.native_tools = False
            self.use_responses_api = False
            self.vision_enabled = False
            self.reasoning_enabled = False
            self.supports_reasoning = False
            self.supported_reasoning_levels = None
            self.reasoning_effort = None
            self.service_tier = None
        elif self.api_key is None and self.provider:
            self.api_key = os.getenv(f"{self.provider.upper()}_API_KEY")

        if self.client_preference == "litellm" and "/" not in self.model:
            print(
                f"Warning: Model '{self.model}' for LiteLLM preference lacks "
                f"provider prefix. Assuming '{self.provider}/{self.model}'."
            )
            self.model = f"{self.provider}/{self.model}"

        if self.max_history_tokens is None:
            if self.max_context_window_tokens is not None:
                self.max_history_tokens = safe_context_window(
                    self.max_context_window_tokens
                )
            else:
                self.max_history_tokens = get_default_max_history_tokens()

        # TODO: move this to the gateway.
        # Auto-detect vision support
        if self.vision_enabled is None:
            model_lower = self.model.lower()
            if self.provider == "anthropic" and "claude-3" in model_lower:
                self.vision_enabled = True
            elif self.provider == "openai" and (
                "gpt-4" in model_lower
                and ("vision" in model_lower or "o" in model_lower)
            ):
                self.vision_enabled = True
            elif (
                self.provider == "google"
                and "gemini" in model_lower
                and "nano" not in model_lower
            ):
                self.vision_enabled = True
            elif self.client_preference == "litellm" and "llava" in model_lower:
                self.vision_enabled = True
            else:
                self.vision_enabled = False

        # Auto-detect reasoning support
        if self.supports_reasoning is None:
            self.supports_reasoning = self._detect_reasoning_support()

        # Set default reasoning configuration for reasoning-capable models
        if (
            self.supports_reasoning
            and not self.reasoning_enabled
            and not self._reasoning_enabled_explicit
        ):
            # An explicit effort or token budget also requests reasoning. Keep
            # enabled implicit so selecting another model can infer it afresh.
            if (
                self.reasoning_effort is not None
                or self.reasoning_max_tokens is not None
            ):
                self.reasoning_enabled = True
            elif not self.reasoning_exclude:
                self.reasoning_enabled = True
                # Set default reasoning effort based on model type
                if self._uses_effort_style():
                    self.reasoning_effort = "max" if is_modal_kimi_k3 else "medium"
                elif self._uses_max_tokens_style():
                    self.reasoning_max_tokens = 2000

        self.supports_vision = self.vision_enabled
        self.streaming_enabled = self.streaming_enabled

    @property
    def max_tokens(self) -> Optional[int]:
        """Backward-compatible alias for `max_output_tokens`. Deprecated."""
        warnings.warn(
            "ModelConfig.max_tokens is deprecated. Use max_output_tokens instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.max_output_tokens

    @max_tokens.setter
    def max_tokens(self, value: Optional[int]) -> None:
        warnings.warn(
            "ModelConfig.max_tokens is deprecated. Use max_output_tokens instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.max_output_tokens = value

    def _detect_reasoning_support(self) -> bool:
        """Auto-detect if the model supports reasoning tokens."""
        model_lower = self.model.lower()

        # DeepSeek R1 models
        if "deepseek" in model_lower and (
            "r1" in model_lower or "reasoning" in model_lower
        ):
            return True

        # RunInfra-hosted DeepSeek V4 reasoning models
        if self.provider.lower() == "runinfra" and "deepseek-v4" in model_lower:
            return True

        # OpenAI o-series and GPT-5+ models (reasoning is MANDATORY for GPT-5.2+)
        # See: https://openrouter.ai/openai/gpt-5.2/api - "Mandatory reasoning"
        if any(
            pattern in model_lower
            for pattern in ["o1", "o3", "openai/o", "gpt-5", "gpt-6"]
        ):
            return True

        # Gemini thinking models and Gemini 2.5 Pro
        if "gemini" in model_lower and (
            "thinking" in model_lower or "2.5" in model_lower or "2-5" in model_lower
        ):
            return True

        # Anthropic models with reasoning (Claude 3.7+ with reasoning support)
        if "anthropic" in model_lower and "claude" in model_lower:
            # Newer Claude models support reasoning
            if any(
                version in model_lower
                for version in ["3.7", "claude-4", "sonnet-4", "opus-4"]
            ):
                return True

        # Grok models
        if "grok" in model_lower:
            return True

        if self.provider.lower() == "modal" and (
            "kimi-k3" in model_lower or "kimi_k3" in model_lower
        ):
            return True

        return False

    def _uses_effort_style(self) -> bool:
        """Check if model uses effort-style reasoning configuration."""
        model_lower = self.model.lower()
        # OpenAI reasoning models use effort-style (low/medium/high)
        return any(
            pattern in model_lower
            for pattern in [
                "o1",
                "o3",
                "grok",
                "openai/o",
                "gpt-5",
                "gpt-6",
                "kimi-k3",
                "kimi_k3",
                "deepseek-v4",
            ]
        )

    def _uses_max_tokens_style(self) -> bool:
        """Check if model uses max_tokens-style reasoning configuration."""
        model_lower = self.model.lower()
        return any(
            pattern in model_lower
            for pattern in ["gemini", "anthropic", "claude", "thinking"]
        )

    def get_reasoning_config(self) -> Optional[Dict[str, Any]]:
        """Get the reasoning configuration for API requests."""
        if not self.reasoning_enabled:
            return None

        explicit_override = (
            self.reasoning_effort is not None
            or self.reasoning_max_tokens is not None
            or self.reasoning_exclude
        )
        if not self.supports_reasoning and not explicit_override:
            return None

        config: Dict[str, Any] = {}

        # If effort/max_tokens was explicitly set (e.g., variant override),
        # preserve that intent across providers.
        if self.reasoning_effort:
            config["effort"] = self.reasoning_effort
        elif self.reasoning_max_tokens is not None:
            config["max_tokens"] = self.reasoning_max_tokens
        elif self._uses_effort_style():
            config["effort"] = "high"
        elif self._uses_max_tokens_style():
            config["max_tokens"] = 16000

        if self.reasoning_exclude:
            config["exclude"] = True

        return config

    def get_config(self) -> Dict[str, Any]:
        config = {
            "model": self.model,
            "provider": self.provider,
            "client_preference": self.client_preference,
            "supports_vision": self.supports_vision,
            "vision_enabled": self.vision_enabled,
            "streaming_enabled": self.streaming_enabled,
            "native_tools": self.native_tools,
            "supports_reasoning": self.supports_reasoning,
            "reasoning_enabled": self.reasoning_enabled,
            "use_responses_api": self.use_responses_api,
            "interrupt_on_action": self.interrupt_on_action,
            "interrupt_on_tool_call": self.interrupt_on_tool_call,
            "service_tier": self.service_tier,
            "debug_upstream": self.debug_upstream,
        }
        if self.provider == "openai":
            config.update(responses_capabilities(vars(self)))
            if self.verbosity:
                config["verbosity"] = self.verbosity
        if self.api_base:
            config["api_base"] = self.api_base
        if self.max_output_tokens is not None:
            config["max_output_tokens"] = self.max_output_tokens
        if self.max_context_window_tokens is not None:
            config["max_context_window_tokens"] = self.max_context_window_tokens
        if self.temperature is not None:
            config["temperature"] = self.temperature
        if self.max_history_tokens is not None:
            config["max_history_tokens"] = self.max_history_tokens

        # Add reasoning config if enabled
        reasoning_config = self.get_reasoning_config()
        if reasoning_config:
            config["reasoning_config"] = reasoning_config

        return config

    @classmethod
    def from_env(cls):
        client_pref = os.getenv("PENGUIN_CLIENT_PREFERENCE", "openrouter")
        default_provider = "openrouter" if client_pref == "openrouter" else "anthropic"
        provider = os.getenv("PENGUIN_PROVIDER", default_provider)

        default_model = "anthropic/claude-3-5-sonnet-20240620"
        local = resolve_local_selector(provider, os.getenv("PENGUIN_MODEL"))
        if local:
            provider, default_model = local
            if not default_model:
                raise ValueError("Choose an installed local model first.")
        elif client_pref == "litellm":
            default_model = os.getenv(
                "PENGUIN_MODEL", f"{provider}/claude-3-5-sonnet-20240620"
            )
        elif client_pref == "openrouter":
            # OpenRouter models are typically prefixed with the provider.
            default_model = os.getenv("PENGUIN_MODEL", "openai/gpt-4o")
        else:
            default_model = os.getenv("PENGUIN_MODEL", "claude-3-5-sonnet-20240620")

        # Parse reasoning configuration from environment
        raw_reasoning_enabled = os.getenv("PENGUIN_REASONING_ENABLED")
        reasoning_enabled = (
            raw_reasoning_enabled.strip().lower() == "true"
            if isinstance(raw_reasoning_enabled, str)
            and raw_reasoning_enabled.strip()
            else None
        )
        raw_reasoning_effort = os.getenv("PENGUIN_REASONING_EFFORT")
        reasoning_effort = (
            raw_reasoning_effort.strip().lower()
            if isinstance(raw_reasoning_effort, str) and raw_reasoning_effort.strip()
            else None
        )
        reasoning_max_tokens = os.getenv("PENGUIN_REASONING_MAX_TOKENS")
        reasoning_exclude = os.getenv("PENGUIN_REASONING_EXCLUDE", "").lower() == "true"
        allowed_efforts = {
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        }

        if provider == "openai" and is_openai_astra_63(default_model):
            allowed_efforts.add("persistent")

        service_tier = (
            os.getenv("PENGUIN_OPENAI_SERVICE_TIER")
            or os.getenv("OPENAI_SERVICE_TIER")
        )

        return cls(
            model=default_model,
            provider=provider,
            client_preference=client_pref,
            api_base=None if local else os.getenv("PENGUIN_API_BASE"),
            max_output_tokens=_output_limit(),
            max_context_window_tokens=_context_limit(),
            temperature=float(os.getenv("PENGUIN_TEMPERATURE"))
            if os.getenv("PENGUIN_TEMPERATURE")
            else 0.7,
            max_history_tokens=int(os.getenv("PENGUIN_MAX_HISTORY_TOKENS"))
            if os.getenv("PENGUIN_MAX_HISTORY_TOKENS")
            else None,
            vision_enabled=os.getenv("PENGUIN_VISION_ENABLED", "").lower() == "true"
            if os.getenv("PENGUIN_VISION_ENABLED") != ""
            else None,
            streaming_enabled=os.getenv("PENGUIN_STREAMING_ENABLED", "true").lower()
            == "true",
            reasoning_enabled=reasoning_enabled,
            reasoning_effort=reasoning_effort
            if reasoning_effort in allowed_efforts
            else None,
            reasoning_max_tokens=int(reasoning_max_tokens)
            if reasoning_max_tokens
            else None,
            reasoning_exclude=reasoning_exclude,
            use_responses_api=os.getenv("PENGUIN_USE_RESPONSES_API", "false").lower()
            == "true",
            interrupt_on_action=os.getenv("PENGUIN_INTERRUPT_ON_ACTION", "true").lower()
            != "false",
            interrupt_on_tool_call=os.getenv(
                "PENGUIN_INTERRUPT_ON_TOOL_CALL", "false"
            ).lower()
            == "true",
            service_tier=normalize_openai_service_tier(service_tier),
            debug_upstream=os.getenv("OPENROUTER_DEBUG", "").lower() == "true",
        )

    @classmethod
    def for_model(
        cls,
        model_name: str,
        provider: Optional[str] = None,
        client_preference: Optional[str] = None,
        model_configs: Optional[Dict[str, Dict[str, Any]]] = None,
    ):
        """Create ModelConfig for a model, resolving from model_configs.

        Args:
            model_name: The model identifier (e.g., "openai/gpt-5")
            provider: Provider override.
            client_preference: Client preference override
            model_configs: Dict of model-specific configs from config.yml

        Returns:
            ModelConfig instance with model-specific settings applied
        """
        # Load model_configs from config if not provided
        if model_configs is None:
            from penguin.config import load_config

            config_data = load_config()
            model_configs = config_data.get("model_configs", {})

        # Look up model-specific config
        model_specific = model_configs.get(model_name, {})
        local = resolve_local_selector(
            provider or model_specific.get("provider"), model_name
        )
        if local:
            provider, model_name = local

        # Extract provider from model name if not provided
        if provider is None:
            if "/" in model_name:
                provider = model_name.split("/")[0]
            else:
                provider = model_specific.get("provider", "openrouter")

        # Determine client preference
        if client_preference is None:
            client_preference = model_specific.get(
                "client_preference",
                "openrouter" if provider == "openrouter" else "native",
            )

        reasoning_config = model_specific.get("reasoning")
        if not isinstance(reasoning_config, dict):
            reasoning_config = {}

        supported_reasoning_levels = model_reasoning_levels(
            provider, model_name, model_specific.get("supported_reasoning_levels")
        )
        configured_reasoning_effort = reasoning_effort_from_metadata(
            reasoning_config.get("effort", model_specific.get("reasoning_effort"))
        )
        default_reasoning_effort = reasoning_effort_from_metadata(
            model_specific.get("default_reasoning_level")
        )
        fixed_levels = [
            level for level in supported_reasoning_levels if level != "persistent"
        ]
        fallback_reasoning_effort = (
            fixed_levels[(len(fixed_levels) - 1) // 2] if fixed_levels else None
        )
        if supported_reasoning_levels:
            supported_reasoning_set = set(supported_reasoning_levels)
            if (
                configured_reasoning_effort
                and configured_reasoning_effort not in supported_reasoning_set
            ):
                logger.warning(
                    "Ignoring unsupported configured reasoning effort %r for model %s; "
                    "supported=%s fallback=%r",
                    configured_reasoning_effort,
                    model_name,
                    list(supported_reasoning_levels),
                    fallback_reasoning_effort,
                )
                configured_reasoning_effort = None
            if (
                default_reasoning_effort
                and default_reasoning_effort not in supported_reasoning_set
            ):
                logger.warning(
                    "Ignoring unsupported default reasoning effort %r for model %s; "
                    "supported=%s fallback=%r",
                    default_reasoning_effort,
                    model_name,
                    list(supported_reasoning_levels),
                    fallback_reasoning_effort,
                )
                default_reasoning_effort = None

        if reasoning_config.get("enabled") is not None:
            reasoning_enabled = bool(reasoning_config.get("enabled"))
        elif model_specific.get("reasoning_enabled") is not None:
            reasoning_enabled = bool(model_specific.get("reasoning_enabled"))
        elif supported_reasoning_levels:
            reasoning_enabled = True
        else:
            reasoning_enabled = None

        # Build ModelConfig with model-specific settings
        return cls(
            model=model_name,
            provider=provider,
            client_preference=client_preference,
            api_base=(
                None
                if local
                else model_specific.get("api_base") or os.getenv("PENGUIN_API_BASE")
            ),
            max_output_tokens=model_specific.get("max_output_tokens")
            or model_specific.get("max_tokens")
            or _output_limit(),
            max_context_window_tokens=model_specific.get("max_context_window_tokens")
            or model_specific.get("context_window")
            or _context_limit(),
            temperature=(
                model_specific["temperature"]
                if model_specific.get("temperature") is not None
                else float(os.getenv("PENGUIN_TEMPERATURE") or "0.7")
            ),
            streaming_enabled=model_specific.get("streaming_enabled", True),
            vision_enabled=model_specific.get("vision_enabled"),
            max_history_tokens=model_specific.get("max_history_tokens")
            or (
                int(os.getenv("PENGUIN_MAX_HISTORY_TOKENS"))
                if os.getenv("PENGUIN_MAX_HISTORY_TOKENS")
                else None
            ),
            reasoning_enabled=reasoning_enabled,
            reasoning_effort=(
                configured_reasoning_effort
                or default_reasoning_effort
                or fallback_reasoning_effort
            ),
            reasoning_max_tokens=reasoning_config.get(
                "max_tokens", model_specific.get("reasoning_max_tokens")
            ),
            reasoning_exclude=bool(
                reasoning_config.get("exclude", model_specific.get("reasoning_exclude"))
            ),
            supports_reasoning=(
                True
                if supported_reasoning_levels
                else model_specific.get("supports_reasoning")
            ),
            supported_reasoning_levels=list(supported_reasoning_levels) or None,
            native_tools=model_specific.get("native_tools"),
            use_responses_api=bool(model_specific.get("use_responses_api", False)),
            use_assistants_api=bool(model_specific.get("use_assistants_api", False))
            and not local,
            verbosity=normalize_verbosity(model_specific.get("verbosity")),
            **(responses_capabilities(model_specific) if provider == "openai" else {}),
            service_tier=normalize_openai_service_tier(
                model_specific.get("service_tier")
                or os.getenv("PENGUIN_OPENAI_SERVICE_TIER")
                or os.getenv("OPENAI_SERVICE_TIER")
            ),
        )


# =============================================================================
# MODEL SPECS SERVICE - Cached OpenRouter API fetching
# =============================================================================

@dataclass
class ModelSpecs:
    """Specifications for an LLM model from OpenRouter."""

    model_id: str
    name: str
    context_length: int
    max_output_tokens: Optional[int]
    provider: str
    pricing_prompt: Optional[float] = None  # per 1M tokens
    pricing_completion: Optional[float] = None  # per 1M tokens
    supports_vision: bool = False
    supports_reasoning: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "name": self.name,
            "context_length": self.context_length,
            "max_output_tokens": self.max_output_tokens,
            "provider": self.provider,
            "pricing_prompt": self.pricing_prompt,
            "pricing_completion": self.pricing_completion,
            "supports_vision": self.supports_vision,
            "supports_reasoning": self.supports_reasoning,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModelSpecs":
        return cls(
            model_id=data["model_id"],
            name=data["name"],
            context_length=data["context_length"],
            max_output_tokens=data["max_output_tokens"],
            provider=data["provider"],
            pricing_prompt=data.get("pricing_prompt"),
            pricing_completion=data.get("pricing_completion"),
            supports_vision=data.get("supports_vision", False),
            supports_reasoning=data.get("supports_reasoning", False),
        )


@dataclass
class _CacheEntry:
    """Cache entry with TTL."""

    specs: ModelSpecs
    fetched_at: float

    def is_expired(self, ttl_seconds: float) -> bool:
        return (time.time() - self.fetched_at) > ttl_seconds


class ModelSpecsService:
    """Service for fetching and caching model specifications from OpenRouter.

    Features:
    - In-memory cache with configurable TTL
    - Disk cache for persistence across restarts
    - Async batch fetching from OpenRouter API
    """

    DEFAULT_TTL_SECONDS = 3600  # 1 hour
    CACHE_FILE_NAME = "model_specs_cache.json"
    API_URL = "https://openrouter.ai/api/v1/models"
    API_TIMEOUT = 10.0

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        enable_disk_cache: bool = True,
    ):
        self.ttl_seconds = ttl_seconds
        self.enable_disk_cache = enable_disk_cache
        self._cache: Dict[str, _CacheEntry] = {}
        self._all_models: list[Dict[str, Any]] = []  # Raw API data for model_selector
        self._all_models_fetched = False
        self._fetch_lock = asyncio.Lock()

        if cache_dir:
            self._cache_dir = cache_dir
        else:
            self._cache_dir = Path.home() / ".penguin" / "cache"

        if enable_disk_cache:
            self._load_disk_cache()

    async def get_specs(
        self, model_id: str, force_refresh: bool = False
    ) -> Optional[ModelSpecs]:
        """Get specifications for a model."""
        if not force_refresh:
            cached = self._cache.get(model_id)
            if cached and not cached.is_expired(self.ttl_seconds):
                return cached.specs

        specs = await self._fetch_single(model_id)
        if specs:
            self._cache[model_id] = _CacheEntry(specs=specs, fetched_at=time.time())
            if self.enable_disk_cache:
                self._save_disk_cache()
        return specs

    async def get_specs_dict(
        self, model_id: str, force_refresh: bool = False
    ) -> Dict[str, Any]:
        """Get specifications as a dictionary (for backwards compatibility)."""
        specs = await self.get_specs(model_id, force_refresh)
        if specs:
            return {
                "context_length": specs.context_length,
                "max_output_tokens": specs.max_output_tokens,
                "name": specs.name,
                "provider": specs.provider,
                "supports_vision": specs.supports_vision,
                "supports_reasoning": specs.supports_reasoning,
            }
        return {}

    async def get_all_models(self, force_refresh: bool = False) -> list[Dict[str, Any]]:
        """Get all models from OpenRouter (for model_selector UI)."""
        if not force_refresh and self._all_models_fetched and self._all_models:
            return self._all_models

        await self.preload_all()
        return self._all_models

    async def preload_all(self) -> int:
        """Preload all model specs from OpenRouter API."""
        async with self._fetch_lock:
            if self._all_models_fetched:
                return len(self._cache)

            try:
                import httpx

                async with httpx.AsyncClient() as client:
                    response = await client.get(self.API_URL, timeout=self.API_TIMEOUT)
                    response.raise_for_status()
                    data = response.json()
                    models = data.get("data", [])

                    self._all_models = models  # Store raw data for model_selector
                    now = time.time()
                    for model in models:
                        model_id = model.get("id")
                        if not model_id:
                            continue
                        specs = self._parse_api_model(model)
                        if specs:
                            self._cache[model_id] = _CacheEntry(
                                specs=specs, fetched_at=now
                            )

                    self._all_models_fetched = True
                    if self.enable_disk_cache:
                        self._save_disk_cache()

                    logger.info(
                        f"Preloaded {len(self._cache)} model specs from OpenRouter"
                    )
                    return len(self._cache)

            except Exception as e:
                logger.warning(f"Failed to preload model specs: {e}")
                return len(self._cache)

    def get_cached_specs(self, model_id: str) -> Optional[ModelSpecs]:
        """Get specs from cache only (no API call)."""
        cached = self._cache.get(model_id)
        if cached and not cached.is_expired(self.ttl_seconds):
            return cached.specs
        return None

    def list_cached_models(self) -> list[str]:
        """List all cached model IDs."""
        return list(self._cache.keys())

    def clear_cache(self) -> None:
        """Clear all cached specs."""
        self._cache.clear()
        self._all_models = []
        self._all_models_fetched = False
        if self.enable_disk_cache:
            cache_file = self._cache_dir / self.CACHE_FILE_NAME
            if cache_file.exists():
                cache_file.unlink()

    async def _fetch_single(self, model_id: str) -> Optional[ModelSpecs]:
        """Fetch specs for a single model from API."""
        async with self._fetch_lock:
            try:
                import httpx

                async with httpx.AsyncClient() as client:
                    response = await client.get(self.API_URL, timeout=self.API_TIMEOUT)
                    response.raise_for_status()
                    data = response.json()
                    models = data.get("data", [])

                    for model in models:
                        if model.get("id") == model_id:
                            return self._parse_api_model(model)

                    logger.debug(f"Model {model_id} not found in OpenRouter API")
                    return None

            except Exception as e:
                logger.debug(f"Failed to fetch specs for {model_id}: {e}")
                return None

    def _parse_api_model(self, model: Dict[str, Any]) -> Optional[ModelSpecs]:
        """Parse OpenRouter API model response into ModelSpecs."""
        model_id = model.get("id")
        if not model_id:
            return None

        raw_context_length = model.get("context_length")
        try:
            context_length = int(raw_context_length)
        except (TypeError, ValueError):
            logger.debug(
                "Skipping OpenRouter model %s with invalid context_length=%r",
                model_id,
                raw_context_length,
            )
            return None
        max_output = model.get("top_provider", {}).get("max_completion_tokens")
        if not max_output:
            max_output = model.get("max_output_tokens")
        try:
            max_output = int(max_output) if max_output else None
        except (TypeError, ValueError):
            max_output = None
        if (
            context_length is not None
            and context_length > 0
            and max_output
            and max_output >= int(context_length * SUSPICIOUS_MAX_OUTPUT_RATIO)
        ):
            logger.debug(
                "Ignoring suspicious OpenRouter max_completion_tokens=%s for %s "
                "with context_length=%s",
                max_output,
                model_id,
                context_length,
            )
            max_output = None

        provider = model_id.split("/")[0] if "/" in model_id else "unknown"

        pricing = model.get("pricing", {})
        pricing_prompt = pricing_completion = None
        try:
            if pricing.get("prompt"):
                pricing_prompt = float(pricing["prompt"]) * 1_000_000
            if pricing.get("completion"):
                pricing_completion = float(pricing["completion"]) * 1_000_000
        except (ValueError, TypeError):
            pass

        architecture = model.get("architecture", {})
        modality = architecture.get("modality", "")
        supports_vision = "image" in modality or "multimodal" in modality.lower()

        model_lower = model_id.lower()
        supports_reasoning = any(
            pattern in model_lower
            for pattern in [
                "o1",
                "o3",
                "r1",
                "thinking",
                "reasoning",
                "gpt-5",
                "claude-3.7",
                "claude-4",
                "gemini-2.5",
                "deepseek-r1",
            ]
        )

        return ModelSpecs(
            model_id=model_id,
            name=model.get("name", model_id),
            context_length=context_length,
            max_output_tokens=max_output,
            provider=provider,
            pricing_prompt=pricing_prompt,
            pricing_completion=pricing_completion,
            supports_vision=supports_vision,
            supports_reasoning=supports_reasoning,
        )

    def _load_disk_cache(self) -> None:
        """Load cache from disk."""
        cache_file = self._cache_dir / self.CACHE_FILE_NAME
        if not cache_file.exists():
            return

        try:
            with open(cache_file, "r") as f:
                data = json.load(f)

            for model_id, entry_data in data.items():
                try:
                    specs = ModelSpecs.from_dict(entry_data["specs"])
                    fetched_at = entry_data.get("fetched_at", 0)
                    self._cache[model_id] = _CacheEntry(
                        specs=specs, fetched_at=fetched_at
                    )
                except (KeyError, TypeError) as e:
                    logger.debug(f"Skipping invalid cache entry for {model_id}: {e}")

            logger.debug(f"Loaded {len(self._cache)} model specs from disk cache")

        except Exception as e:
            logger.debug(f"Failed to load disk cache: {e}")

    def _save_disk_cache(self) -> None:
        """Save cache to disk."""
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file = self._cache_dir / self.CACHE_FILE_NAME

            data = {}
            for model_id, entry in self._cache.items():
                data[model_id] = {
                    "specs": entry.specs.to_dict(),
                    "fetched_at": entry.fetched_at,
                }

            with open(cache_file, "w") as f:
                json.dump(data, f, indent=2)

        except Exception as e:
            logger.debug(f"Failed to save disk cache: {e}")


# Global singleton instance
_specs_service: Optional[ModelSpecsService] = None


def get_model_specs_service() -> ModelSpecsService:
    """Get the global ModelSpecsService instance."""
    global _specs_service
    if _specs_service is None:
        _specs_service = ModelSpecsService()
    return _specs_service


async def fetch_model_specs(model_id: str) -> Dict[str, Any]:
    """Convenience function to fetch model specs."""
    service = get_model_specs_service()
    return await service.get_specs_dict(model_id)
