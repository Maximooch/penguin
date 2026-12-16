"""Per-engine OpenAI usage accounting and opt-in task spending guard.

Pricing is deliberately supplied by configuration instead of being embedded in
Penguin. Provider prices change, and treating an unknown price as free would
make a spending guard worse than useless.
"""

from __future__ import annotations

import os
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from threading import Lock
from typing import Any

__all__ = [
    "Pricing",
    "Spending",
    "SpendingConfigurationError",
    "SpendingCostUnknown",
    "SpendingLimitExceeded",
]

_LIMIT_ENV = "PENGUIN_OPENAI_TASK_LIMIT_USD"
_INPUT_PRICE_ENV = "PENGUIN_OPENAI_INPUT_USD_PER_MILLION_TOKENS"
_CACHED_INPUT_PRICE_ENV = "PENGUIN_OPENAI_CACHED_INPUT_USD_PER_MILLION_TOKENS"
_OUTPUT_PRICE_ENV = "PENGUIN_OPENAI_OUTPUT_USD_PER_MILLION_TOKENS"
_MILLION = Decimal(1_000_000)
_TERMINAL_STATUSES = frozenset({"completed", "failed", "incomplete", "cancelled"})
_TERMINAL_EVENT_TYPES = frozenset(
    {
        "response.completed",
        "response.failed",
        "response.incomplete",
        "response.cancelled",
    }
)


class SpendingConfigurationError(ValueError):
    """Raised when spending configuration is missing, partial, or invalid."""


class SpendingLimitExceeded(RuntimeError):
    """Raised before a request when the configured task limit is exhausted."""

    def __init__(
        self,
        *,
        limit_usd: float,
        estimated_cost_usd: float,
        snapshot: dict[str, Any],
    ) -> None:
        self.limit_usd = limit_usd
        self.estimated_cost_usd = estimated_cost_usd
        self.snapshot = snapshot
        super().__init__(
            "OpenAI task spending limit reached: "
            f"estimated ${estimated_cost_usd:.6f} against ${limit_usd:.6f} limit"
        )


class SpendingCostUnknown(RuntimeError):
    """Raised when an enabled guard cannot safely determine accrued cost."""

    def __init__(self, *, snapshot: dict[str, Any]) -> None:
        self.snapshot = snapshot
        super().__init__(
            "OpenAI task cost is unknown because a terminal response did not "
            "contain valid usage; refusing another request"
        )


def _decimal(value: Any, *, name: str) -> Decimal:
    if isinstance(value, bool):
        raise SpendingConfigurationError(f"{name} must be a non-negative number")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise SpendingConfigurationError(
            f"{name} must be a non-negative number"
        ) from exc
    if not parsed.is_finite() or parsed < 0:
        raise SpendingConfigurationError(f"{name} must be a non-negative number")
    return parsed


@dataclass(frozen=True)
class Pricing:
    """OpenAI token rates in USD per one million tokens.

    ``cached_input_usd_per_million_tokens`` is optional. When omitted, cached
    tokens are charged at the regular input rate rather than silently treated as
    free.
    """

    input_usd_per_million_tokens: Any
    output_usd_per_million_tokens: Any
    cached_input_usd_per_million_tokens: Any | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "input_usd_per_million_tokens",
            _decimal(
                self.input_usd_per_million_tokens,
                name="input_usd_per_million_tokens",
            ),
        )
        object.__setattr__(
            self,
            "output_usd_per_million_tokens",
            _decimal(
                self.output_usd_per_million_tokens,
                name="output_usd_per_million_tokens",
            ),
        )
        if self.cached_input_usd_per_million_tokens is not None:
            object.__setattr__(
                self,
                "cached_input_usd_per_million_tokens",
                _decimal(
                    self.cached_input_usd_per_million_tokens,
                    name="cached_input_usd_per_million_tokens",
                ),
            )

    @property
    def cached_input_rate(self) -> Decimal:
        """Return the explicit cached rate or the safe regular-input fallback."""

        cached = self.cached_input_usd_per_million_tokens
        return (
            cached if isinstance(cached, Decimal) else self.input_usd_per_million_tokens
        )


class Spending:
    """Track native OpenAI usage and enforce an optional per-task USD cap.

    Construct one instance for each engine run. Call :meth:`check` immediately
    before every provider request, :meth:`record` once a terminal response is
    available, and :meth:`snapshot` for diagnostic or user-visible reporting.
    """

    def __init__(
        self,
        limit_usd: Any | None = None,
        pricing: Pricing | Mapping[str, Any] | None = None,
    ) -> None:
        env_limit = os.getenv(_LIMIT_ENV)
        raw_limit = limit_usd if limit_usd is not None else env_limit
        self._limit_usd = (
            _decimal(raw_limit, name="limit_usd") if raw_limit is not None else None
        )

        self._pricing = self._resolve_pricing(pricing)
        self._rates = {}
        raw = os.getenv("PENGUIN_OPENAI_RATES_JSON") if pricing is None else None
        if raw:
            try:
                rates = json.loads(raw)
                if not isinstance(rates, dict):
                    raise ValueError
                for name, values in rates.items():
                    self._rates[name] = Pricing(**values)
            except (ValueError, TypeError) as exc:
                raise SpendingConfigurationError(
                    "Expected a JSON object mapping model:tier to token rates"
                ) from exc
        if self._limit_usd is not None and self._pricing is None and not self._rates:
            raise SpendingConfigurationError(
                "OpenAI task spending limit requires explicit input and output pricing"
            )

        self._input_tokens = 0
        self._cached_input_tokens = 0
        self._output_tokens = 0
        self._total_tokens = 0
        self._estimated_cost_usd = Decimal(0) if self._pricing or self._rates else None
        self._cost_known = self._pricing is not None or bool(self._rates)
        self._terminal_responses = 0
        self._recorded_response_ids: set[str] = set()
        self._lock = Lock()

    @staticmethod
    def _resolve_pricing(
        pricing: Pricing | Mapping[str, Any] | None,
    ) -> Pricing | None:
        if isinstance(pricing, Pricing):
            return pricing
        if pricing is not None:
            if not isinstance(pricing, Mapping):
                raise SpendingConfigurationError(
                    "pricing must be Pricing or a mapping of per-million-token rates"
                )
            try:
                return Pricing(**dict(pricing))
            except TypeError as exc:
                raise SpendingConfigurationError(
                    "pricing requires input_usd_per_million_tokens and "
                    "output_usd_per_million_tokens"
                ) from exc

        env_values = {
            "input_usd_per_million_tokens": os.getenv(_INPUT_PRICE_ENV),
            "cached_input_usd_per_million_tokens": os.getenv(_CACHED_INPUT_PRICE_ENV),
            "output_usd_per_million_tokens": os.getenv(_OUTPUT_PRICE_ENV),
        }
        configured = {
            key: value for key, value in env_values.items() if value is not None
        }
        if not configured:
            return None
        if (
            env_values["input_usd_per_million_tokens"] is None
            or env_values["output_usd_per_million_tokens"] is None
        ):
            raise SpendingConfigurationError(
                "OpenAI pricing configuration requires both input and output rates"
            )
        return Pricing(**env_values)

    def _rate(self, model, tier):
        return self._rates.get(
            f"{model}:{tier or 'default'}", self._rates.get(model, self._pricing)
        )

    def check(self, model: str = "", tier: str | None = None) -> None:
        """Refuse a new request if accounting is unsafe or the cap is exhausted."""

        with self._lock:
            if self._limit_usd is None:
                return
            snapshot = self._snapshot_unlocked()
            if (
                self._rate(model, tier) is None
                or not self._cost_known
                or self._estimated_cost_usd is None
            ):
                raise SpendingCostUnknown(snapshot=snapshot)
            if self._estimated_cost_usd >= self._limit_usd:
                raise SpendingLimitExceeded(
                    limit_usd=float(self._limit_usd),
                    estimated_cost_usd=float(self._estimated_cost_usd),
                    snapshot=snapshot,
                )

    def record(self, response_dict: Mapping[str, Any]) -> bool:
        """Record one terminal OpenAI response.

        Returns ``True`` when a new terminal response was accounted for and
        ``False`` for nonterminal or duplicate responses. A terminal response
        with missing or malformed usage makes cost unknown; an enabled guard
        then fails closed on its next :meth:`check`.
        """

        if not isinstance(response_dict, Mapping):
            raise TypeError("response_dict must be a mapping")

        event_type = str(response_dict.get("type") or "").strip().lower()
        payload: Mapping[str, Any] = response_dict
        nested = response_dict.get("response")
        if isinstance(nested, Mapping):
            payload = nested

        status = str(payload.get("status") or "").strip().lower()
        if event_type not in _TERMINAL_EVENT_TYPES and status not in _TERMINAL_STATUSES:
            return False

        response_id_value = payload.get("id") or response_dict.get("id")
        response_id = (
            str(response_id_value).strip() if response_id_value is not None else ""
        )

        with self._lock:
            if response_id and response_id in self._recorded_response_ids:
                return False
            if response_id:
                self._recorded_response_ids.add(response_id)
            self._terminal_responses += 1

            usage = payload.get("usage")
            parsed = self._parse_usage(usage)
            if parsed is None:
                self._cost_known = False
                self._estimated_cost_usd = None
                return True

            input_tokens, cached_tokens, output_tokens, total_tokens = parsed
            self._input_tokens += input_tokens
            self._cached_input_tokens += cached_tokens
            self._output_tokens += output_tokens
            self._total_tokens += total_tokens

            rate = self._rate(payload.get("model"), payload.get("service_tier"))
            if rate is None:
                self._cost_known = False
                self._estimated_cost_usd = None
                return True

            if self._cost_known and self._estimated_cost_usd is not None:
                uncached_tokens = input_tokens - cached_tokens
                cost = (
                    Decimal(uncached_tokens) * rate.input_usd_per_million_tokens
                    + Decimal(cached_tokens) * rate.cached_input_rate
                    + Decimal(output_tokens) * rate.output_usd_per_million_tokens
                ) / _MILLION
                self._estimated_cost_usd += cost
            return True

    @staticmethod
    def _parse_usage(usage: Any) -> tuple[int, int, int, int] | None:
        if not isinstance(usage, Mapping):
            return None
        try:
            input_tokens = int(usage["input_tokens"])
            output_tokens = int(usage["output_tokens"])
            details = usage.get("input_tokens_details")
            cached_tokens = (
                int(details.get("cached_tokens", 0))
                if isinstance(details, Mapping)
                else 0
            )
            total_value = usage.get("total_tokens")
            total_tokens = (
                int(total_value)
                if total_value is not None
                else input_tokens + output_tokens
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if (
            input_tokens < 0
            or output_tokens < 0
            or cached_tokens < 0
            or cached_tokens > input_tokens
            or total_tokens < 0
        ):
            return None
        return input_tokens, cached_tokens, output_tokens, total_tokens

    def snapshot(self) -> dict[str, Any]:
        """Return diagnostic-safe usage, pricing, and guard state."""

        with self._lock:
            return self._snapshot_unlocked()

    def _snapshot_unlocked(self) -> dict[str, Any]:
        estimated = (
            float(self._estimated_cost_usd)
            if self._estimated_cost_usd is not None
            else None
        )
        remaining = None
        if self._limit_usd is not None and self._estimated_cost_usd is not None:
            remaining = float(
                max(self._limit_usd - self._estimated_cost_usd, Decimal(0))
            )

        pricing = None
        if self._pricing is not None:
            pricing = {
                "input": float(self._pricing.input_usd_per_million_tokens),
                "cached_input": float(self._pricing.cached_input_rate),
                "output": float(self._pricing.output_usd_per_million_tokens),
            }

        return {
            "enabled": self._limit_usd is not None,
            "limit_usd": (
                float(self._limit_usd) if self._limit_usd is not None else None
            ),
            "estimated_cost_usd": estimated,
            "remaining_usd": remaining,
            "pricing_configured": self._pricing is not None or bool(self._rates),
            "pricing_usd_per_million_tokens": pricing,
            "input_tokens": self._input_tokens,
            "cached_input_tokens": self._cached_input_tokens,
            "output_tokens": self._output_tokens,
            "total_tokens": self._total_tokens,
            "terminal_responses": self._terminal_responses,
            "cost_known": self._cost_known,
        }
