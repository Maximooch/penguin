"""Deterministic calendar and operator-intent checks without a running daemon."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from penguin.scheduler import ScheduledJob
from penguin.scheduler.cadence import parse_cron, utc_seconds


def _at(text: str) -> int:
    return utc_seconds(datetime.fromisoformat(text).replace(tzinfo=timezone.utc))


@pytest.mark.parametrize(
    ("cron", "start", "expected"),
    [
        ("* * * * *", "2026-12-31T23:59:59", "2027-01-01T00:00"),
        ("*/15 8-12 * * 1-5", "2026-12-25T12:45", "2026-12-28T08:00"),
        ("10,40 8-16/2 * * *", "2026-12-30T10:10", "2026-12-30T10:40"),
        ("0 0 29 2 *", "2096-02-29", "2104-02-29"),
        ("0 6 * * 7", "2026-12-25", "2026-12-27T06:00"),
        ("0 6 * * 0", "2026-12-25", "2026-12-27T06:00"),
        ("0 6 30 * 0", "2026-12-27T06:00", "2026-12-30T06:00"),
        ("0 6 30 * 0", "2026-12-24", "2026-12-27T06:00"),
    ],
)
def test_next_occurrence(cron: str, start: str, expected: str) -> None:
    assert parse_cron(cron).after(_at(start)) == _at(expected)


@pytest.mark.parametrize(
    "cron",
    [
        "",
        "* * *",
        "60 1 * * *",
        "0 24 * * *",
        "0 1 * 13 *",
        "1 1 * * 8",
        "0 0 31 2 *",
        "0 1 0 * *",
        "*/0 * * * *",
        "0-5/0 * * * *",
        "0 12-1 * * *",
        "3/2 * * * *",
        "0 1 * * MON",
        "0 1 * * ,",
        "*" * 257,
    ],
)
def test_invalid_or_impossible_cron_fails_at_registration(cron: str) -> None:
    with pytest.raises(ValueError):
        ScheduledJob("one", "report", "local", "model", 2, 10, cron_expression=cron)


def test_timezone_must_be_explicit_and_heartbeat_keeps_its_phase() -> None:
    with pytest.raises(ValueError, match="timezone"):
        utc_seconds(datetime(2026, 1, 1))
    assert utc_seconds(datetime.fromisoformat("2026-03-08T03:10:00-04:00")) == _at(
        "2026-03-08T07:10:00"
    )
    job = ScheduledJob(
        "watch", "private", "local", "model", 3, 90, interval_seconds=60, project_id="p"
    )
    assert job.next_due(600, 60) == 660
    assert job.next_due(672, 60) == 720
    assert job.policy.total_cost_micros == 270
    assert "private" not in repr(job)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"interval_seconds": 3},
        {"project_id": None},
        {"cron_expression": "* * * * *"},
        {"max_runs": True},
        {"max_runs": 0},
        {"maximum_micros": 0},
        {"maximum_micros": 2**53 - 1},
        {"id": "../job"},
        {"provider": " "},
        {"timeout_seconds": 0},
        {"max_runs": 50_000},
        {"prompt": ""},
        {"prompt": "x" * 16_385},
        {"agent_id": "child/slash"},
        {"delivery": "webhook"},
        {"api_base": "https://user:pass@example.invalid"},
        {"api_base": "https://example.invalid?token=bad"},
    ],
)
def test_invalid_job_cannot_be_approved(kwargs: dict[str, object]) -> None:
    job = ScheduledJob(
        "watch", "secret", "fake", "model", 2, 10, interval_seconds=60, project_id="p"
    )
    with pytest.raises(ValueError):
        replace(job, **kwargs)
