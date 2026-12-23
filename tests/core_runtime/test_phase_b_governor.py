"""Deterministic tests for Phase B ElasticRuntimeConfig and ElasticBudgetGovernor."""

from __future__ import annotations

import pytest

from penguin.core_runtime.elastic_governor import (
    DEFAULT_BALANCED_CORES,
    DEFAULT_EV_MAX_CORES,
    MAX_SURGE_CORES,
    ElasticBudgetGovernor,
    ElasticRuntimeConfig,
    clear_session_governor,
    get_session_governor,
)


def test_config_from_dict_and_env_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ElasticRuntimeConfig.from_dict_and_env(
        {
            "enabled": True,
            "llm_cores_enabled": True,
            "fast_model": "deepseek/deepseek-v4.1-flash-1214",
            "fast_provider": "openrouter",
            "budget_mode": "balanced",
            "max_parallel_llm_cores": 4,
            "stall_threshold_ms": 2500,
        }
    )
    assert cfg.enabled is True
    assert cfg.llm_cores_enabled is True
    assert cfg.fast_model == "deepseek/deepseek-v4.1-flash-1214"
    assert cfg.fast_provider == "openrouter"
    assert cfg.max_parallel_llm_cores == 4
    assert cfg.stall_threshold_ms == 2500.0

    # Env overrides config.yml cleanly, including surge mode up to 32 cores
    monkeypatch.setenv("PENGUIN_ELASTIC_FAST_MODEL", "glm-5.3-flash")
    monkeypatch.setenv("PENGUIN_ELASTIC_BUDGET_MODE", "ev_max")
    monkeypatch.setenv("PENGUIN_ELASTIC_MAX_CORES", "64")  # clamped to 32
    cfg2 = ElasticRuntimeConfig.from_dict_and_env({"fast_model": "old-model"})
    assert cfg2.fast_model == "glm-5.3-flash"
    assert cfg2.budget_mode == "ev_max"
    assert cfg2.max_parallel_llm_cores == MAX_SURGE_CORES == 32


def test_ev_max_default_surge_width_is_16() -> None:
    cfg_bal = ElasticRuntimeConfig.from_dict_and_env({"budget_mode": "balanced"})
    cfg_ev = ElasticRuntimeConfig.from_dict_and_env({"budget_mode": "ev_max"})
    assert cfg_bal.max_parallel_llm_cores == DEFAULT_BALANCED_CORES == 3
    assert cfg_ev.max_parallel_llm_cores == DEFAULT_EV_MAX_CORES == 16


def test_balanced_governor_enforces_miss_cooldown_and_cost_ratio() -> None:
    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="balanced",
        posture="enforce",
        max_parallel_llm_cores=3,
        max_extra_cost_ratio=0.25,
        miss_cooldown_streak=3,
        cooldown_turns=2,
    )
    gov = ElasticBudgetGovernor(session_id="s-bal", config=cfg)
    gov.record_primary_cost(0.10)  # ratio cap = $0.025

    # Admitted initially
    d0 = gov.admit(2, kind="stall")
    assert d0.allowed is True
    assert d0.permitted_cores == 2

    # 3 consecutive misses trigger cooldown
    for _ in range(3):
        gov.record_e_core_outcome(cost_usd=0.001, hit=False)

    d_cool = gov.admit(1, kind="stall")
    assert d_cool.allowed is False
    assert d_cool.reason == "miss_streak_cooldown"

    # Ticking turns clears cooldown
    gov.tick_turn()
    assert gov.admit(1, kind="stall").allowed is False
    gov.tick_turn()
    assert gov.admit(1, kind="stall").allowed is True

    # Cost ratio cap trips when E-core spend exceeds 25% of primary spend
    gov.record_e_core_outcome(cost_usd=0.03, hit=True)
    d_ratio = gov.admit(1, kind="fanout")
    assert d_ratio.allowed is False
    assert d_ratio.reason == "extra_cost_ratio_exceeded"


def test_ev_max_governor_bypasses_ratio_and_supports_32_core_surge() -> None:
    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="ev_max",
        posture="enforce",
        max_parallel_llm_cores=32,
        max_extra_cost_ratio=0.10,
        miss_cooldown_streak=2,
    )
    gov = ElasticBudgetGovernor(session_id="s-ev", config=cfg)
    gov.record_primary_cost(0.01)
    for _ in range(4):
        gov.record_e_core_outcome(cost_usd=0.05, hit=False)

    decision = gov.admit(32, kind="fanout")
    assert decision.allowed is True
    assert decision.permitted_cores == 32

    granted = gov.acquire_slots(24)
    assert granted == 24
    # Only 8 slots remain while 24 are in flight
    d_mid = gov.admit(16, kind="fanout")
    assert d_mid.allowed is True
    assert d_mid.permitted_cores == 8
    gov.release_slots(24)
    assert gov.snapshot()["peak_surge_cores"] == 24


def test_posture_warn_and_hard_session_cap() -> None:
    cfg_warn = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="balanced",
        posture="warn",
        max_session_e_core_usd=0.10,
    )
    gov = ElasticBudgetGovernor(session_id="s-warn", config=cfg_warn)
    gov.record_e_core_outcome(cost_usd=0.08, hit=True)
    d70 = gov.admit(1, kind="stall")
    assert d70.allowed is True
    assert d70.warning_note is not None and "80%" in d70.warning_note

    gov.record_e_core_outcome(cost_usd=0.05, hit=True)
    # warn posture logs warning but does not hard-block
    d_over = gov.admit(1, kind="stall")
    assert d_over.allowed is True
    assert d_over.warning_note is not None

    # enforce posture hard-blocks at session cap even in ev_max
    cfg_hard = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="ev_max",
        posture="enforce",
        max_session_e_core_usd=0.10,
    )
    gov.refresh_config(cfg_hard)
    d_blocked = gov.admit(1, kind="fanout")
    assert d_blocked.allowed is False
    assert d_blocked.reason == "max_session_e_core_usd_exceeded"


def test_session_governor_registry_isolation() -> None:
    clear_session_governor("s-iso")
    g1 = get_session_governor("s-iso")
    g2 = get_session_governor("s-iso")
    assert g1 is g2
    clear_session_governor("s-iso")
    g3 = get_session_governor("s-iso")
    assert g3 is not g1
    clear_session_governor("s-iso")
