"""Validated context-selection settings and provider limits."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "ContextBudgets",
    "ContextPolicy",
    "ContextProviderCapabilities",
    "ConversationSummaryPolicy",
    "ProjectContextPolicy",
    "ToolOutputPolicy",
]


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ContextBudgets(_Settings):
    """Fractions of the input budget allocated to the main message categories."""

    system: float = Field(0.10, ge=0, le=1)
    project_context: float = Field(0.25, ge=0, le=1)
    dialog_recent: float = Field(0.60, ge=0, le=1)
    tool_outputs: float = Field(0.05, ge=0, le=1)

    @model_validator(mode="after")
    def check_total(self) -> ContextBudgets:
        """Allow unallocated space, while keeping the four shares within the cap."""
        if sum(self.model_dump().values()) > 1 + 1e-9:
            raise ValueError("context.budgets fractions must sum to at most 1")
        return self


class ConversationSummaryPolicy(_Settings):
    """Explicit, operator-controlled limits for optional dialogue summaries."""

    enabled: bool = False
    trigger: float = Field(0.55, gt=0, le=1)
    target: float = Field(0.35, gt=0, lt=1)
    model: str | None = Field(
        None, max_length=160, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$"
    )
    max_input_tokens: int = Field(12_000, ge=256, le=128_000)
    max_output_tokens: int = Field(1_200, ge=64, le=8192)
    min_savings: float = Field(0.20, gt=0, lt=1)
    retry_after_messages: int = Field(8, ge=1, le=1024)
    timeout_seconds: float = Field(30, gt=0, le=300)

    @model_validator(mode="after")
    def check_thresholds(self) -> ConversationSummaryPolicy:
        """Do not allow callers to disable hysteresis or route via a URL."""
        if self.target >= self.trigger:
            raise ValueError("summarize.target must be below summarize.trigger")
        if self.max_output_tokens >= self.max_input_tokens:
            raise ValueError("Summary output must be smaller than its input")
        if self.model and ("//" in self.model or ".." in self.model):
            raise ValueError("Expected a model identifier on the active provider")
        return self


class ProjectContextPolicy(_Settings):
    """Cap automatic references independently of explicitly attached files."""

    retrieval: Literal["selective", "eager", "off"] = "selective"
    autoload_budget: float = Field(0.10, ge=0, le=1)
    max_tokens: int = Field(4096, ge=0)


class ToolOutputPolicy(_Settings):
    """Bound the model-facing representation independently of persisted results."""

    old_result_policy: Literal["keep", "digest", "artifact_only", "placeholder"] = (
        "digest"
    )
    protect_recent_tokens: int = Field(8_000, ge=0)
    max_old_result_chars: int = Field(1_000, ge=128)
    max_turn_chars: int | None = Field(32_000, ge=128)


_PRESETS = {
    "speed": {
        "ceiling": 0.45,
        "target_prompt_tokens": 24_000,
        "tool_outputs": {
            "protect_recent_tokens": 4_000,
            "max_old_result_chars": 512,
            "max_turn_chars": 16_000,
        },
    },
    "balanced": {},
    "coherence": {
        "ceiling": 0.85,
        "target_prompt_tokens": 96_000,
        "tool_outputs": {"protect_recent_tokens": 16_000},
    },
    "archival": {
        "ceiling": 0.85,
        "target_prompt_tokens": None,
        "budgets": {
            "project_context": 0.30,
            "dialog_recent": 0.40,
            "tool_outputs": 0.20,
        },
        "tool_outputs": {
            "old_result_policy": "keep",
            "protect_recent_tokens": 0,
            "max_turn_chars": None,
        },
    },
}


class ContextPolicy(_Settings):
    """Immutable settings shared by the root conversation and its agents."""

    # Context loading (paths and scratchpad_dir) shares
    # this YAML section. Preserve those keys for its existing consumers.
    model_config = ConfigDict(extra="allow", frozen=True, strict=True)

    strategy: Literal["speed", "balanced", "coherence", "archival"] = "balanced"
    ceiling: float = Field(0.70, gt=0, le=1)
    target_prompt_tokens: int | None = Field(48_000, gt=0)
    budgets: ContextBudgets = Field(default_factory=ContextBudgets)
    tool_outputs: ToolOutputPolicy = Field(default_factory=ToolOutputPolicy)
    autoload_project_docs: bool = True
    load_from_project: bool = True
    project_context: ProjectContextPolicy = Field(default_factory=ProjectContextPolicy)
    summarize: ConversationSummaryPolicy = Field(
        default_factory=ConversationSummaryPolicy
    )

    @model_validator(mode="before")
    @classmethod
    def apply_preset(cls, raw: Any) -> Any:
        """Merge explicit fields, including null targets, over preset defaults."""
        if not isinstance(raw, Mapping):
            return raw
        defaults = _PRESETS.get(str(raw.get("strategy")), {})
        settings = {**defaults, **raw}
        for field in ("budgets", "tool_outputs"):
            if isinstance(raw.get(field), Mapping):
                settings[field] = {**defaults.get(field, {}), **raw[field]}
        return settings

    @classmethod
    def from_config(cls, config: Any) -> ContextPolicy:
        """Read a Config object or a merged settings dictionary."""
        raw = _setting(config, "context")
        if isinstance(raw, cls):
            return raw
        return cls.model_validate({} if raw is None else raw)

    def input_limit(self, window_tokens: int, history_limit: int | None = None) -> int:
        """Apply the fraction once, then honor tighter absolute input bounds."""
        fraction_limit = max(1, int(window_tokens * Decimal(str(self.ceiling))))
        return min(
            fraction_limit,
            self.target_prompt_tokens or fraction_limit,
            history_limit or fraction_limit,
        )


def _setting(config: Any, name: str) -> Any:
    if isinstance(config, Mapping):
        return config.get(name)
    return getattr(config, name, None)


def _positive_int(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


@dataclass(frozen=True)
class ContextProviderCapabilities:
    """Context-related features explicitly advertised by a provider."""

    provider: str = ""
    model: str = ""
    max_context_tokens: int | None = None
    max_output_tokens: int | None = None
    supports_prompt_cache: bool = False
    supports_explicit_cache_breakpoints: bool = False
    supports_prompt_cache_key: bool = False
    supports_deferred_tools: bool = False
    supports_tool_namespaces: bool = False
    supports_tool_choice_subset: bool = False
    supports_stateful_continuation: bool = False
    supports_server_compaction: bool = False
    supports_vision: bool = False
    supports_vision_prefix_cache: bool = False

    @classmethod
    def from_client(cls, client: Any) -> ContextProviderCapabilities:
        """Treat unknown flags as unsupported, including for legacy clients."""
        getter = getattr(client, "get_provider_capabilities", None)
        caps = getter() if callable(getter) else None
        details = _setting(caps, "provider_data")

        def supported(name: str) -> bool:
            return _setting(details, name) is True

        return cls(
            provider=str(_setting(caps, "provider") or ""),
            model=str(_setting(caps, "model") or ""),
            max_context_tokens=_positive_int(_setting(caps, "max_context_tokens")),
            max_output_tokens=_positive_int(_setting(caps, "max_output_tokens")),
            supports_prompt_cache=_setting(caps, "prompt_cache") is True,
            supports_explicit_cache_breakpoints=supported(
                "supports_explicit_cache_breakpoints"
            ),
            supports_prompt_cache_key=supported("supports_prompt_cache_key"),
            supports_deferred_tools=supported("supports_deferred_tools"),
            supports_tool_namespaces=supported("supports_tool_namespaces"),
            supports_tool_choice_subset=supported("supports_tool_choice_subset"),
            supports_stateful_continuation=_setting(caps, "resumable") is True,
            supports_server_compaction=supported("supports_server_compaction"),
            supports_vision=_setting(caps, "vision") is True,
            supports_vision_prefix_cache=supported("supports_vision_prefix_cache"),
        )

    def model_limits(
        self, model: Any, fallback: Any, default: int
    ) -> tuple[int, int | None]:
        """Resolve raw model capacity separately from the buffered history limit."""
        configured = _positive_int(_setting(model, "max_context_window_tokens"))
        history = _positive_int(_setting(model, "max_history_tokens"))
        advertised = self.max_context_tokens
        if configured or advertised:
            return min(x for x in (configured, advertised) if x is not None), history
        window = (
            _positive_int(_setting(fallback, "max_context_window_tokens"))
            or _positive_int(_setting(fallback, "context_window"))
            or default
        )
        return window, history
