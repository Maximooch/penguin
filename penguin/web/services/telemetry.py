"""Resource bounds for long-lived telemetry streams."""

from __future__ import annotations

import math

__all__ = ["telemetry_interval"]


def telemetry_interval(value: str | None) -> float:
    """Accept a finite client preference without permitting a tight poll loop."""
    try:
        interval = float(value) if value is not None else 2.0
    except (ValueError, OverflowError):
        return 2.0
    if not math.isfinite(interval):
        return 2.0
    return max(0.5, min(interval, 60.0))
