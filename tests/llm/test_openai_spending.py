from __future__ import annotations

import pytest

from penguin.llm.openai_spending import (
    Pricing,
    Spending,
    SpendingConfigurationError,
    SpendingCostUnknown,
    SpendingLimitExceeded,
)


def response(
    response_id: str = "resp_1",
    *,
    input_tokens: int = 1_000_000,
    cached_tokens: int = 0,
    output_tokens: int = 1_000_000,
    status: str = "completed",
) -> dict:
    return {
        "id": response_id,
        "status": status,
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": cached_tokens},
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }


def test_no_configuration_is_disabled_and_never_reports_zero_cost(monkeypatch) -> None:
    for name in (
        "PENGUIN_OPENAI_TASK_LIMIT_USD",
        "PENGUIN_OPENAI_INPUT_USD_PER_MILLION_TOKENS",
        "PENGUIN_OPENAI_CACHED_INPUT_USD_PER_MILLION_TOKENS",
        "PENGUIN_OPENAI_OUTPUT_USD_PER_MILLION_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)

    spending = Spending()
    spending.check()
    assert spending.record(response()) is True

    assert spending.snapshot() == {
        "enabled": False,
        "limit_usd": None,
        "estimated_cost_usd": None,
        "remaining_usd": None,
        "pricing_configured": False,
        "pricing_usd_per_million_tokens": None,
        "input_tokens": 1_000_000,
        "cached_input_tokens": 0,
        "output_tokens": 1_000_000,
        "total_tokens": 2_000_000,
        "terminal_responses": 1,
        "cost_known": False,
    }


def test_explicit_pricing_records_input_cached_and_output_cost() -> None:
    spending = Spending(
        pricing=Pricing(
            input_usd_per_million_tokens="2.00",
            cached_input_usd_per_million_tokens="0.50",
            output_usd_per_million_tokens="8.00",
        )
    )

    spending.record(
        response(input_tokens=1_000_000, cached_tokens=250_000, output_tokens=100_000)
    )

    snapshot = spending.snapshot()
    assert snapshot["estimated_cost_usd"] == pytest.approx(2.425)
    assert snapshot["input_tokens"] == 1_000_000
    assert snapshot["cached_input_tokens"] == 250_000
    assert snapshot["output_tokens"] == 100_000
    assert snapshot["cost_known"] is True


def test_cached_tokens_use_regular_input_price_when_cached_rate_is_omitted() -> None:
    spending = Spending(
        pricing={
            "input_usd_per_million_tokens": 2,
            "output_usd_per_million_tokens": 8,
        }
    )

    spending.record(
        response(input_tokens=1_000_000, cached_tokens=500_000, output_tokens=0)
    )

    assert spending.snapshot()["estimated_cost_usd"] == pytest.approx(2.0)


def test_guard_rejects_next_request_after_limit_is_reached() -> None:
    spending = Spending(
        limit_usd="1.00",
        pricing={
            "input_usd_per_million_tokens": 1,
            "output_usd_per_million_tokens": 4,
        },
    )

    spending.check()
    spending.record(response(input_tokens=500_000, output_tokens=125_000))

    with pytest.raises(SpendingLimitExceeded) as raised:
        spending.check()

    assert raised.value.limit_usd == pytest.approx(1.0)
    assert raised.value.estimated_cost_usd == pytest.approx(1.0)
    assert raised.value.snapshot["remaining_usd"] == pytest.approx(0.0)


def test_zero_limit_is_an_explicit_enabled_guard() -> None:
    spending = Spending(
        limit_usd=0,
        pricing={
            "input_usd_per_million_tokens": 1,
            "output_usd_per_million_tokens": 1,
        },
    )

    with pytest.raises(SpendingLimitExceeded):
        spending.check()


def test_enabled_guard_requires_explicit_pricing() -> None:
    with pytest.raises(SpendingConfigurationError, match="pricing"):
        Spending(limit_usd=1, pricing=None)


def test_environment_configuration_is_opt_in_and_explicit(monkeypatch) -> None:
    monkeypatch.setenv("PENGUIN_OPENAI_TASK_LIMIT_USD", "0.75")
    monkeypatch.setenv("PENGUIN_OPENAI_INPUT_USD_PER_MILLION_TOKENS", "1.25")
    monkeypatch.setenv("PENGUIN_OPENAI_CACHED_INPUT_USD_PER_MILLION_TOKENS", "0.125")
    monkeypatch.setenv("PENGUIN_OPENAI_OUTPUT_USD_PER_MILLION_TOKENS", "10.00")

    spending = Spending()
    snapshot = spending.snapshot()

    assert snapshot["enabled"] is True
    assert snapshot["limit_usd"] == pytest.approx(0.75)
    assert snapshot["pricing_usd_per_million_tokens"] == {
        "input": pytest.approx(1.25),
        "cached_input": pytest.approx(0.125),
        "output": pytest.approx(10.0),
    }


def test_partial_or_invalid_configuration_fails_loudly(monkeypatch) -> None:
    monkeypatch.setenv("PENGUIN_OPENAI_INPUT_USD_PER_MILLION_TOKENS", "not-a-number")

    with pytest.raises(SpendingConfigurationError):
        Spending()

    with pytest.raises(SpendingConfigurationError):
        Spending(
            pricing={
                "input_usd_per_million_tokens": 1,
                "output_usd_per_million_tokens": -1,
            }
        )


def test_terminal_response_is_recorded_once_by_response_id() -> None:
    spending = Spending(
        pricing={
            "input_usd_per_million_tokens": 1,
            "output_usd_per_million_tokens": 2,
        }
    )
    terminal = response(input_tokens=100, output_tokens=20)

    assert spending.record(terminal) is True
    assert spending.record(terminal) is False

    snapshot = spending.snapshot()
    assert snapshot["terminal_responses"] == 1
    assert snapshot["input_tokens"] == 100
    assert snapshot["output_tokens"] == 20


def test_record_unwraps_terminal_event_and_ignores_nonterminal_response() -> None:
    spending = Spending(
        pricing={
            "input_usd_per_million_tokens": 1,
            "output_usd_per_million_tokens": 2,
        }
    )

    assert spending.record(response(status="in_progress")) is False
    assert (
        spending.record(
            {"type": "response.completed", "response": response("resp_terminal")}
        )
        is True
    )
    assert spending.snapshot()["terminal_responses"] == 1


def test_missing_usage_makes_cost_unknown_and_guard_fails_closed() -> None:
    spending = Spending(
        limit_usd=5,
        pricing={
            "input_usd_per_million_tokens": 1,
            "output_usd_per_million_tokens": 2,
        },
    )

    spending.record({"id": "resp_unknown", "status": "failed"})

    snapshot = spending.snapshot()
    assert snapshot["estimated_cost_usd"] is None
    assert snapshot["cost_known"] is False
    with pytest.raises(SpendingCostUnknown):
        spending.check()


def test_snapshot_contains_no_response_ids_or_response_payload_data() -> None:
    spending = Spending(
        pricing={
            "input_usd_per_million_tokens": 1,
            "output_usd_per_million_tokens": 2,
        }
    )
    terminal = response("resp_secret")
    terminal["api_key"] = "sk-secret"
    terminal["output"] = [{"content": [{"text": "private prompt material"}]}]

    spending.record(terminal)
    serialized = repr(spending.snapshot())

    assert "resp_secret" not in serialized
    assert "sk-secret" not in serialized
    assert "private prompt material" not in serialized


def test_served_rate_and_unknown_cap(monkeypatch):
    monkeypatch.setenv(
        "PENGUIN_OPENAI_RATES_JSON",
        '{"m:priority":{"input_usd_per_million_tokens":2,"output_usd_per_million_tokens":4}}',
    )
    spending = Spending(limit_usd=5)
    spending.check("m", "priority")
    with pytest.raises(SpendingCostUnknown):
        spending.check("other", "priority")
    spending.record(dict(response(), model="m", service_tier="priority"))
    assert spending.snapshot()["estimated_cost_usd"] == 6
    with pytest.raises(SpendingLimitExceeded):
        spending.check("m", "priority")
