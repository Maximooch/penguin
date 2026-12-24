"""Phase B Elastic Core configuration and adaptive Cost & Governor discipline.

Combines production agent harness patterns:
- ``pi-budget-guard`` three-mode posture (``observe`` / ``warn`` / ``enforce``)
  with 70%/90% budget-pressure steering warnings.
- Hard per-session dollar caps (``max_session_e_core_usd``) alongside
  proportional spend-ratio ceilings in ``balanced`` mode.
- Bayesian Beta-Binomial speculative hit-rate posterior + consecutive-miss
  cooldown to curb wasted speculation.
- Explicit ``ev_max`` surge mode unlocking parallel read fan-out waves up to
  32 ephemeral E-cores when expected value justifies raw compute.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import sys
import threading
from typing import Any, Literal, Optional

__all__ = [
    "AdmissionDecision",
    "DEFAULT_BALANCED_CORES",
    "DEFAULT_EV_MAX_CORES",
    "ElasticBudgetGovernor",
    "ElasticBudgetMode",
    "ElasticRuntimeConfig",
    "GovernorPosture",
    "MAX_SURGE_CORES",
    "clear_session_governor",
    "get_session_governor",
    "resolve_elastic_config",
]

ElasticBudgetMode = Literal["balanced", "ev_max"]
GovernorPosture = Literal["observe", "warn", "enforce"]

MAX_SURGE_CORES = 32
DEFAULT_BALANCED_CORES = 3
DEFAULT_EV_MAX_CORES = 16


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_float(
    raw: Any,
    default: float,
    *,
    min_value: float = 0.0,
    max_value: Optional[float] = None,
) -> float:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value < min_value:
        value = min_value
    if max_value is not None and value > max_value:
        value = max_value
    return value


def _parse_optional_float(
    raw: Any,
    default: Optional[float] = None,
    *,
    min_value: float = 0.0,
) -> Optional[float]:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return max(min_value, value)


def _parse_int(
    raw: Any,
    default: int,
    *,
    min_value: int = 1,
    max_value: int = MAX_SURGE_CORES,
) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(min_value, min(max_value, value))


@dataclass(frozen=True)
class ElasticRuntimeConfig:
    """Resolved Phase A/B elastic-core settings from ``config.yml`` + env."""

    enabled: bool = False
    llm_cores_enabled: bool = False
    fast_model: Optional[str] = None
    fast_provider: Optional[str] = None
    budget_mode: ElasticBudgetMode = "balanced"
    posture: GovernorPosture = "enforce"
    max_parallel_llm_cores: int = DEFAULT_BALANCED_CORES
    stall_threshold_ms: float = 3000.0
    max_extra_cost_ratio: float = 0.25
    max_session_e_core_usd: Optional[float] = None
    miss_cooldown_streak: int = 3
    cooldown_turns: int = 2
    min_abort_confidence: float = 0.92
    allow_speculative_patch: bool = True

    @classmethod
    def from_dict_and_env(
        cls,
        data: Optional[dict[str, Any]] = None,
    ) -> "ElasticRuntimeConfig":
        """Build config from a ``config.yml`` ``elastic`` mapping plus env overrides."""
        cfg = data if isinstance(data, dict) else {}

        enabled = _parse_bool(
            os.getenv("PENGUIN_ELASTIC_CORES"),
            default=_parse_bool(cfg.get("enabled"), default=False),
        )
        llm_cores_enabled = _parse_bool(
            os.getenv("PENGUIN_ELASTIC_LLM_CORES"),
            default=_parse_bool(cfg.get("llm_cores_enabled"), default=False),
        )

        raw_fast_model = os.getenv("PENGUIN_ELASTIC_FAST_MODEL")
        if raw_fast_model is None:
            raw_fast_model = cfg.get("fast_model")
        fast_model = (
            str(raw_fast_model).strip()
            if raw_fast_model is not None and str(raw_fast_model).strip()
            else None
        )

        raw_fast_provider = os.getenv("PENGUIN_ELASTIC_FAST_PROVIDER")
        if raw_fast_provider is None:
            raw_fast_provider = cfg.get("fast_provider")
        fast_provider = (
            str(raw_fast_provider).strip()
            if raw_fast_provider is not None and str(raw_fast_provider).strip()
            else None
        )

        raw_mode = (
            os.getenv("PENGUIN_ELASTIC_BUDGET_MODE")
            or cfg.get("budget_mode")
            or "balanced"
        )
        mode_norm = str(raw_mode).strip().lower()
        budget_mode: ElasticBudgetMode = (
            "ev_max" if mode_norm in {"ev_max", "ev-max", "surge", "unbounded"} else "balanced"
        )

        raw_posture = (
            os.getenv("PENGUIN_ELASTIC_GOVERNOR_POSTURE")
            or cfg.get("posture")
            or "enforce"
        )
        posture_norm = str(raw_posture).strip().lower()
        posture: GovernorPosture = (
            posture_norm
            if posture_norm in {"observe", "warn", "enforce"}
            else "enforce"
        )  # type: ignore[assignment]

        default_cores = (
            DEFAULT_EV_MAX_CORES if budget_mode == "ev_max" else DEFAULT_BALANCED_CORES
        )
        raw_cores = os.getenv("PENGUIN_ELASTIC_MAX_CORES")
        if raw_cores is None:
            raw_cores = cfg.get("max_parallel_llm_cores")
        max_parallel_llm_cores = _parse_int(
            raw_cores,
            default_cores,
            min_value=1,
            max_value=MAX_SURGE_CORES,
        )

        stall_threshold_ms = _parse_float(
            os.getenv("PENGUIN_ELASTIC_STALL_MS")
            if os.getenv("PENGUIN_ELASTIC_STALL_MS") is not None
            else cfg.get("stall_threshold_ms"),
            3000.0,
            min_value=50.0,
            max_value=60000.0,
        )

        max_extra_cost_ratio = _parse_float(
            os.getenv("PENGUIN_ELASTIC_MAX_COST_RATIO")
            if os.getenv("PENGUIN_ELASTIC_MAX_COST_RATIO") is not None
            else cfg.get("max_extra_cost_ratio"),
            0.25,
            min_value=0.01,
            max_value=10.0,
        )

        raw_max_usd = os.getenv("PENGUIN_ELASTIC_MAX_USD")
        if raw_max_usd is None:
            raw_max_usd = cfg.get("max_session_e_core_usd")
        max_session_e_core_usd = _parse_optional_float(raw_max_usd, default=None)

        miss_cooldown_streak = _parse_int(
            cfg.get("miss_cooldown_streak"),
            3,
            min_value=1,
            max_value=20,
        )
        cooldown_turns = _parse_int(
            cfg.get("cooldown_turns"),
            2,
            min_value=1,
            max_value=20,
        )
        min_abort_confidence = _parse_float(
            os.getenv("PENGUIN_ELASTIC_MIN_ABORT_CONFIDENCE")
            if os.getenv("PENGUIN_ELASTIC_MIN_ABORT_CONFIDENCE") is not None
            else cfg.get("min_abort_confidence"),
            0.92,
            min_value=0.5,
            max_value=1.0,
        )
        allow_speculative_patch = _parse_bool(
            os.getenv("PENGUIN_ELASTIC_SPEC_PATCH"),
            default=_parse_bool(cfg.get("allow_speculative_patch"), default=True),
        )

        return cls(
            enabled=enabled,
            llm_cores_enabled=llm_cores_enabled,
            fast_model=fast_model,
            fast_provider=fast_provider,
            budget_mode=budget_mode,
            posture=posture,
            max_parallel_llm_cores=max_parallel_llm_cores,
            stall_threshold_ms=stall_threshold_ms,
            max_extra_cost_ratio=max_extra_cost_ratio,
            max_session_e_core_usd=max_session_e_core_usd,
            miss_cooldown_streak=miss_cooldown_streak,
            cooldown_turns=cooldown_turns,
            min_abort_confidence=min_abort_confidence,
            allow_speculative_patch=allow_speculative_patch,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "llm_cores_enabled": self.llm_cores_enabled,
            "fast_model": self.fast_model,
            "fast_provider": self.fast_provider,
            "budget_mode": self.budget_mode,
            "posture": self.posture,
            "max_parallel_llm_cores": self.max_parallel_llm_cores,
            "stall_threshold_ms": self.stall_threshold_ms,
            "max_extra_cost_ratio": self.max_extra_cost_ratio,
            "max_session_e_core_usd": self.max_session_e_core_usd,
            "miss_cooldown_streak": self.miss_cooldown_streak,
            "cooldown_turns": self.cooldown_turns,
            "min_abort_confidence": self.min_abort_confidence,
            "allow_speculative_patch": self.allow_speculative_patch,
        }


@dataclass(frozen=True)
class AdmissionDecision:
    """Pre-flight admission result returned by ``ElasticBudgetGovernor``."""

    allowed: bool
    reason: str
    permitted_cores: int
    posterior_hit_rate: float
    warning_note: Optional[str] = None


class ElasticBudgetGovernor:
    """Per-session adaptive governor for Phase B elastic E-core LLM spend."""

    def __init__(
        self,
        *,
        session_id: str = "",
        config: Optional[ElasticRuntimeConfig] = None,
    ) -> None:
        self.session_id = session_id
        self.config = config or ElasticRuntimeConfig.from_dict_and_env()
        self._lock = threading.Lock()

        # Spend & accounting
        self.primary_cost_usd: float = 0.0
        self.e_core_cost_usd: float = 0.0
        self.e_core_calls: int = 0
        self.speculative_hits: int = 0
        self.speculative_misses: int = 0
        self.consecutive_misses: int = 0
        self.cooldown_remaining_turns: int = 0
        self.wall_saved_ms: float = 0.0
        self.l1_aborts_triggered: int = 0
        self.peak_surge_cores: int = 0
        self._in_flight_cores: int = 0

        # Mild optimistic Beta(2, 1) prior for speculative hit rate
        self._beta_alpha: float = 2.0
        self._beta_beta: float = 1.0

    @property
    def posterior_hit_rate(self) -> float:
        """Bayesian Beta-Binomial posterior mean hit probability."""
        with self._lock:
            return self._beta_alpha / (self._beta_alpha + self._beta_beta)

    def refresh_config(self, config: Optional[ElasticRuntimeConfig] = None) -> None:
        """Update governor policy dynamically (e.g. env/config reload)."""
        with self._lock:
            self.config = config or ElasticRuntimeConfig.from_dict_and_env()

    def record_primary_cost(self, cost_usd: float) -> None:
        """Accumulate verified primary C0 spend for proportional ratio checks."""
        if cost_usd <= 0.0:
            return
        with self._lock:
            self.primary_cost_usd += float(cost_usd)

    def tick_turn(self) -> None:
        """Advance turn counter, decaying any active miss-streak cooldown."""
        with self._lock:
            if self.cooldown_remaining_turns > 0:
                self.cooldown_remaining_turns -= 1

    def admit(
        self,
        requested_cores: int = 1,
        *,
        kind: Literal["stall", "fanout", "spec_patch"] = "stall",
    ) -> AdmissionDecision:
        """Evaluate whether ``requested_cores`` ephemeral E-cores may launch."""
        req = max(1, int(requested_cores))
        with self._lock:
            cfg = self.config
            posterior = self._beta_alpha / (self._beta_alpha + self._beta_beta)
            available_slots = max(0, cfg.max_parallel_llm_cores - self._in_flight_cores)

            if available_slots <= 0:
                return AdmissionDecision(
                    allowed=False,
                    reason="max_parallel_llm_cores_reached",
                    permitted_cores=0,
                    posterior_hit_rate=posterior,
                )

            permitted = min(req, available_slots, MAX_SURGE_CORES)
            warning: Optional[str] = None

            # 1. Hard session USD cap (applies in both balanced and ev_max)
            if cfg.max_session_e_core_usd is not None:
                cap = cfg.max_session_e_core_usd
                if self.e_core_cost_usd >= cap:
                    if cfg.posture == "enforce":
                        return AdmissionDecision(
                            allowed=False,
                            reason="max_session_e_core_usd_exceeded",
                            permitted_cores=0,
                            posterior_hit_rate=posterior,
                            warning_note=(
                                f"E-core session cap reached "
                                f"(${self.e_core_cost_usd:.4f} >= ${cap:.4f})"
                            ),
                        )
                    warning = (
                        f"E-core spend exceeded session budget "
                        f"(${self.e_core_cost_usd:.4f}/${cap:.4f}, posture={cfg.posture})"
                    )
                elif cap > 0 and self.e_core_cost_usd >= 0.70 * cap:
                    pct = int((self.e_core_cost_usd / cap) * 100)
                    warning = (
                        f"E-core budget pressure: {pct}% of "
                        f"${cap:.4f} cap used"
                    )

            # 2. Balanced-mode throttles (bypassed in ev_max surge mode)
            if cfg.budget_mode == "balanced":
                if self.cooldown_remaining_turns > 0 and kind in {"stall", "spec_patch"}:
                    if cfg.posture == "enforce":
                        return AdmissionDecision(
                            allowed=False,
                            reason="miss_streak_cooldown",
                            permitted_cores=0,
                            posterior_hit_rate=posterior,
                            warning_note=(
                                f"Speculative E-core cooling down "
                                f"({self.cooldown_remaining_turns} turns left)"
                            ),
                        )
                    warning = warning or "Speculative E-core in miss-streak cooldown"

                # Cost-ratio floor ($0.005 baseline avoids blocking turn 1 on cheap Flash)
                cost_baseline = max(self.primary_cost_usd, 0.005)
                ratio_cap_usd = cfg.max_extra_cost_ratio * cost_baseline
                if self.e_core_cost_usd >= ratio_cap_usd:
                    if cfg.posture == "enforce":
                        return AdmissionDecision(
                            allowed=False,
                            reason="extra_cost_ratio_exceeded",
                            permitted_cores=0,
                            posterior_hit_rate=posterior,
                            warning_note=(
                                f"E-core cost ratio cap reached "
                                f"(${self.e_core_cost_usd:.4f} > "
                                f"{cfg.max_extra_cost_ratio:.0%} of ${cost_baseline:.4f})"
                            ),
                        )
                    warning = warning or (
                        f"E-core cost ratio exceeded ({cfg.posture})"
                    )
                elif self.e_core_cost_usd >= 0.70 * ratio_cap_usd:
                    warning = warning or (
                        f"E-core approaching {cfg.max_extra_cost_ratio:.0%} cost ratio"
                    )

                # Posterior EV gate after sufficient warmup observations
                if (
                    kind in {"stall", "spec_patch"}
                    and (self.speculative_hits + self.speculative_misses) >= 5
                    and posterior < 0.25
                ):
                    if cfg.posture == "enforce":
                        return AdmissionDecision(
                            allowed=False,
                            reason="low_posterior_hit_rate",
                            permitted_cores=0,
                            posterior_hit_rate=posterior,
                            warning_note=(
                                f"Speculative posterior hit rate low ({posterior:.2f}); paused"
                            ),
                        )
                    warning = warning or f"Low speculative posterior ({posterior:.2f})"

            return AdmissionDecision(
                allowed=True,
                reason="admitted",
                permitted_cores=permitted,
                posterior_hit_rate=posterior,
                warning_note=warning if cfg.posture in {"warn", "enforce"} else None,
            )

    def acquire_slots(self, count: int) -> int:
        """Reserve up to ``count`` active E-core slots."""
        with self._lock:
            avail = max(0, self.config.max_parallel_llm_cores - self._in_flight_cores)
            granted = max(0, min(int(count), avail, MAX_SURGE_CORES))
            self._in_flight_cores += granted
            self.peak_surge_cores = max(self.peak_surge_cores, self._in_flight_cores)
            return granted

    def release_slots(self, count: int) -> None:
        """Release previously acquired E-core slots."""
        with self._lock:
            self._in_flight_cores = max(0, self._in_flight_cores - max(0, int(count)))

    def record_e_core_outcome(
        self,
        *,
        cost_usd: float = 0.0,
        hit: bool = True,
        wall_saved_ms: float = 0.0,
        aborted: bool = False,
        surge_width: int = 1,
    ) -> None:
        """Record telemetry and update Beta-Binomial posterior after an E-core finishes."""
        with self._lock:
            self.e_core_calls += 1
            self.e_core_cost_usd += max(0.0, float(cost_usd))
            self.wall_saved_ms += max(0.0, float(wall_saved_ms))
            self.peak_surge_cores = max(self.peak_surge_cores, max(1, int(surge_width)))
            if aborted:
                self.l1_aborts_triggered += 1
            if hit:
                self.speculative_hits += 1
                self.consecutive_misses = 0
                self._beta_alpha += 1.0
            else:
                self.speculative_misses += 1
                self.consecutive_misses += 1
                self._beta_beta += 1.0
                if (
                    self.config.budget_mode == "balanced"
                    and self.consecutive_misses >= self.config.miss_cooldown_streak
                ):
                    self.cooldown_remaining_turns = max(
                        self.cooldown_remaining_turns,
                        self.config.cooldown_turns,
                    )

    def snapshot(self) -> dict[str, Any]:
        """Return JSON-safe governor telemetry snapshot."""
        with self._lock:
            total_outcomes = self.speculative_hits + self.speculative_misses
            empirical_hit = (
                self.speculative_hits / total_outcomes if total_outcomes > 0 else 1.0
            )
            posterior = self._beta_alpha / (self._beta_alpha + self._beta_beta)
            return {
                "session_id": self.session_id,
                "budget_mode": self.config.budget_mode,
                "posture": self.config.posture,
                "max_parallel_llm_cores": self.config.max_parallel_llm_cores,
                "in_flight_cores": self._in_flight_cores,
                "peak_surge_cores": self.peak_surge_cores,
                "primary_cost_usd": round(self.primary_cost_usd, 6),
                "e_core_cost_usd": round(self.e_core_cost_usd, 6),
                "e_core_calls": self.e_core_calls,
                "speculative_hits": self.speculative_hits,
                "speculative_misses": self.speculative_misses,
                "empirical_hit_rate": round(empirical_hit, 4),
                "posterior_hit_rate": round(posterior, 4),
                "consecutive_misses": self.consecutive_misses,
                "cooldown_remaining_turns": self.cooldown_remaining_turns,
                "wall_saved_ms": round(self.wall_saved_ms, 2),
                "l1_aborts_triggered": self.l1_aborts_triggered,
            }


_GOV_LOCK = threading.Lock()
_SESSION_GOVERNORS: dict[str, ElasticBudgetGovernor] = {}


def resolve_elastic_config(
    config_data: Optional[dict[str, Any]] = None,
) -> ElasticRuntimeConfig:
    """Resolve effective ``ElasticRuntimeConfig`` from dict/config.yml + env."""
    if config_data is not None:
        section = (
            config_data.get("elastic")
            if isinstance(config_data, dict) and "elastic" in config_data
            else config_data
        )
        return ElasticRuntimeConfig.from_dict_and_env(
            section if isinstance(section, dict) else None
        )
    try:
        cfg_mod = sys.modules.get("penguin.config")
        loaded_config = getattr(cfg_mod, "config", None) if cfg_mod is not None else None
        elastic_cfg = getattr(loaded_config, "elastic", None)
        if isinstance(elastic_cfg, ElasticRuntimeConfig):
            # Re-apply live environment overrides on top of config.yml values
            return ElasticRuntimeConfig.from_dict_and_env(elastic_cfg.to_dict())
    except Exception:
        pass
    return ElasticRuntimeConfig.from_dict_and_env()


def get_session_governor(
    session_id: str,
    *,
    config: Optional[ElasticRuntimeConfig] = None,
) -> ElasticBudgetGovernor:
    """Return the 1-to-1 ``ElasticBudgetGovernor`` for ``session_id``."""
    key = session_id or "default"
    with _GOV_LOCK:
        gov = _SESSION_GOVERNORS.get(key)
        if gov is None:
            gov = ElasticBudgetGovernor(
                session_id=key,
                config=config or resolve_elastic_config(),
            )
            _SESSION_GOVERNORS[key] = gov
        elif config is not None:
            gov.refresh_config(config)
        return gov


def clear_session_governor(session_id: str) -> None:
    """Drop the in-memory governor for ``session_id``."""
    with _GOV_LOCK:
        _SESSION_GOVERNORS.pop(session_id or "default", None)
