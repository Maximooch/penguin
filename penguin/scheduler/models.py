"""Immutable operator intent and safe scheduler status projections."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from penguin.runtime.automation_policy import AutomationPolicy, validate_amount

from .cadence import parse_cron

__all__ = ["ScheduleState", "ScheduledAttempt", "ScheduledJob", "validate_id"]

_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")


def validate_id(value: str) -> str:
    """Reject invalid IDs without silently rewriting an operator's selection."""
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Expected a simple scheduler, project or agent ID")
    return value


def _integer(value: int, name: str, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Expected {name} between {low} and {high}")


@dataclass(frozen=True)
class ScheduledJob:
    """A finite series of tool-free turns on a pinned model and workspace."""

    id: str
    prompt: str = field(repr=False)
    provider: str
    model: str
    max_runs: int
    maximum_micros: int
    cron_expression: str | None = None
    interval_seconds: int | None = None
    project_id: str | None = None
    agent_id: str = "default"
    api_base: str | None = None
    timeout_seconds: int = 600
    delivery: Literal["history", "human"] = "history"

    def __post_init__(self) -> None:
        validate_id(self.id)
        validate_id(self.agent_id)
        if self.project_id is not None:
            validate_id(self.project_id)
        if (
            not isinstance(self.prompt, str)
            or not self.prompt.strip()
            or len(self.prompt.encode()) > 16_384
            or "\x00" in self.prompt
        ):
            raise ValueError("Expected a prompt of up to 16 KiB")
        for value in (self.provider, self.model):
            if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value):
                raise ValueError("Specify the exact provider and model ID")
        if self.api_base is not None:
            if not isinstance(self.api_base, str) or len(self.api_base) > 2048:
                raise ValueError("Invalid API endpoint")
            endpoint = urlsplit(self.api_base)
            if (
                endpoint.scheme not in ("https", "http")
                or not endpoint.hostname
                or endpoint.username is not None
                or endpoint.password is not None
                or endpoint.query
                or endpoint.fragment
            ):
                raise ValueError(
                    "Expected an endpoint without credentials or query parameters"
                )
        if self.delivery not in ("history", "human"):
            raise ValueError("Delivery must be history or human")
        _integer(self.max_runs, "max_runs", 1, 10_000)
        _integer(self.timeout_seconds, "timeout_seconds", 1, 3600)
        if not validate_amount(self.maximum_micros):
            raise ValueError("An explicit positive per-run reservation is required")
        validate_amount(self.max_runs * self.maximum_micros)
        if (self.cron_expression is None) == (self.interval_seconds is None):
            raise ValueError("Choose a cron expression or heartbeat interval")
        if self.interval_seconds is not None:
            _integer(self.interval_seconds, "interval_seconds", 60, 31_536_000)
            if not self.project_id:
                raise ValueError("A heartbeat must watch a project")
        else:
            if not isinstance(self.cron_expression, str):
                raise ValueError("Expected a five-field UTC cron expression")
            parse_cron(self.cron_expression).after(0)

    @property
    def policy(self) -> AutomationPolicy:
        """Reserve one maximum per permitted dispatch, even across restarts."""
        return AutomationPolicy(
            total_cost_micros=self.max_runs * self.maximum_micros,
            max_run_cost_micros=self.maximum_micros,
            timeout_seconds=self.timeout_seconds,
        )

    def next_due(self, now: int, prior: int | None = None) -> int:
        """Coalesce missed occurrences without shifting a heartbeat's phase."""
        if self.interval_seconds is None:
            return parse_cron(self.cron_expression or "").after(now)
        interval = self.interval_seconds
        origin = now if prior is None else prior
        return origin + ((now - origin) // interval + 1) * interval


@dataclass(frozen=True)
class ScheduleState:
    """Public state excludes prompts, API endpoints and credentials."""

    id: str
    automation_id: str
    agent_id: str
    cron_expression: str | None
    interval_seconds: int | None
    project_id: str | None
    next_due: int
    remaining_runs: int
    pause_reason: str | None


@dataclass(frozen=True)
class ScheduledAttempt:
    """One immutable report from the local audit history."""

    id: str
    job_id: str
    due_at: int
    claimed_at: int
    status: str
    reason: str | None
    run_id: str | None
    session_id: str | None
    finished_at: int | None
    delivery: str | None
