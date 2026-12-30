"""Explicit upper bounds and accounting decisions for local automation triggers."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "AutomationBudget",
    "AutomationLimit",
    "AutomationOutcome",
    "AutomationPolicy",
    "AutomationState",
    "evaluate_trigger",
    "validate_amount",
]

_T = TypeVar("_T")
_MAX_AMOUNT = (1 << 53) - 1


def validate_amount(value: int) -> int:
    """Costs are integer millionths of one currency unit, never floats."""
    if type(value) is not int or not 0 <= value <= _MAX_AMOUNT:
        raise ValueError("Expected a nonnegative integer cost in micros")
    return value


class AutomationLimit(RuntimeError):
    """The next operation exceeds its execution allowance."""


@dataclass(frozen=True)
class AutomationPolicy:
    """Cumulative and per-run upper bounds for one named automation."""

    total_cost_micros: int
    max_run_cost_micros: int
    max_concurrent: int = 1
    pause_after_failures: int = 3
    timeout_seconds: int | None = None

    def __post_init__(self) -> None:
        validate_amount(self.total_cost_micros)
        validate_amount(self.max_run_cost_micros)
        if self.max_run_cost_micros > self.total_cost_micros:
            raise ValueError("Per-run budget exceeds total budget")
        for limit in (self.max_concurrent, self.pause_after_failures):
            if type(limit) is not int or not 0 < limit <= 2**31 - 1:
                raise ValueError("Concurrency and failure limits must be positive")
        if self.timeout_seconds is not None and (
            type(self.timeout_seconds) is not int
            or not 0 < self.timeout_seconds <= 2**31 - 1
        ):
            raise ValueError("Automation deadlines must be positive")


@dataclass(frozen=True)
class AutomationState:
    """The ledger distinguishes unknown cost from a measured zero."""

    automation_id: str
    policy: AutomationPolicy
    running: int
    reserved_micros: int
    accounted_micros: int
    unknown_cost_runs: int
    consecutive_failures: int
    pause_reason: str | None


@dataclass(frozen=True)
class AutomationOutcome:
    """Return provider-reported total cost, or None if the actual cost is unknown."""

    status: Literal[
        "succeeded", "failed", "pending_review", "waiting_input", "cancelled"
    ]
    actual_cost_micros: int | None = None

    def __post_init__(self) -> None:
        if self.status not in {
            "succeeded",
            "failed",
            "pending_review",
            "waiting_input",
            "cancelled",
        }:
            raise ValueError("An automation must report an explicit outcome")
        if self.actual_cost_micros is not None:
            validate_amount(self.actual_cost_micros)


def evaluate_trigger(state: AutomationState, maximum_micros: int) -> str | None:
    """Return the first reason for skipping a delivery before any dispatch."""
    validate_amount(maximum_micros)
    if state.pause_reason:
        return "automation_paused"
    policy = state.policy
    if state.running >= policy.max_concurrent:
        return "concurrency_limit"
    if maximum_micros > policy.max_run_cost_micros:
        return "run_cost_limit"
    if (
        state.accounted_micros + state.reserved_micros + maximum_micros
        > policy.total_cost_micros
    ):
        return "total_cost_limit"
    return None


class AutomationBudget:
    """Require an upper bound before each paid operation within an admitted Run."""

    def __init__(self, run_id: str, maximum_micros: int) -> None:
        self.run_id = run_id
        self._remaining = validate_amount(maximum_micros)
        self._lock = threading.Lock()

    @property
    def remaining_micros(self) -> int:
        """Return the upper bound available for additional operations."""
        with self._lock:
            return self._remaining

    async def call(
        self, maximum_micros: int, operation: Callable[[], Awaitable[_T]]
    ) -> _T:
        """Reserve before dispatch, retaining the allowance after failed calls."""
        validate_amount(maximum_micros)
        with self._lock:
            if maximum_micros > self._remaining:
                raise AutomationLimit("Operation exceeds this Run's cost allowance")
            self._remaining -= maximum_micros
        return await operation()
