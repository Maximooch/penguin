"""Small, provider-visible runtime facts for one turn. Never read host labels."""

from __future__ import annotations

import platform
import re
from datetime import datetime
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, PositiveInt, field_validator

from penguin._version import __version__

from .schema import PromptSection, describe_section

__all__ = ["RuntimeEnvelope"]

# Use a conservative allowlist for deployment labels. Local model names, custom
# endpoints and arbitrary model aliases can include private names or filesystem paths.
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_MODEL = re.compile(
    r"(?:(?:openai|anthropic|google|deepseek|meta-llama|mistralai|qwen|x-ai)/)?"
    r"(?:gpt-|o[134](?:-|$)|claude-|gemini-|deepseek-|llama|qwen|mistral|grok-)"
    r"[A-Za-z0-9._-]{0,63}",
    re.IGNORECASE,
)
_PROVIDERS = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "gemini",
        "openrouter",
        "ollama",
        "ollama_cloud",
        "lmstudio",
        "deepseek",
        "mistral",
        "azure",
        "bedrock",
        "groq",
        "xai",
    }
)


def _limit(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


class RuntimeEnvelope(BaseModel):
    """Only these bounded fields can cross from runtime metadata into the model."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    local_time: AwareDatetime
    operating_system: str | None = None
    architecture: str | None = None
    penguin_version: str = __version__
    provider: str | None = None
    model: str | None = None
    context_tokens: PositiveInt | None = None
    max_output_tokens: PositiveInt | None = None

    @field_validator("operating_system", "architecture", "penguin_version")
    @classmethod
    def _label(cls, value: str | None) -> str | None:
        return value if value and _LABEL.fullmatch(value) else None

    @field_validator("model")
    @classmethod
    def _model_name(cls, value: str | None) -> str | None:
        return value if value and _MODEL.fullmatch(value) else None

    @field_validator("provider")
    @classmethod
    def _provider_name(cls, value: str | None) -> str | None:
        return value if value in _PROVIDERS else None

    @classmethod
    def capture(cls, config: Any, *, now: datetime | None = None) -> RuntimeEnvelope:
        """Take one local wall-clock reading, including its UTC offset."""

        provider = getattr(config, "provider", None)
        model = getattr(config, "model", None)
        return cls(
            local_time=(now or datetime.now().astimezone()).replace(microsecond=0),
            operating_system=platform.system(),
            architecture=platform.machine(),
            provider=provider.lower() if isinstance(provider, str) else None,
            model=model if isinstance(model, str) else None,
            context_tokens=_limit(getattr(config, "max_context_window_tokens", None)),
            max_output_tokens=_limit(getattr(config, "max_output_tokens", None)),
        )

    def render(self) -> str:
        """Return a passive data block before the newest user content."""

        data = self.model_dump_json(exclude_none=True)
        return f"<runtime_facts>{data}</runtime_facts>\n\n"

    def diagnostics(self) -> PromptSection:
        """Record the volatile section separately from the stable prompt."""

        return describe_section("runtime_facts", "runtime", self.render(), stable=False)
