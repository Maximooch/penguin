"""UTC cron with explicit bounds and deterministic missed-tick handling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache

__all__ = ["Cron", "parse_cron", "utc_seconds"]

_TERM = re.compile(r"(?P<value>\*|[0-9]+(?:-[0-9]+)?)(?:/(?P<step>[0-9]+))?")


def utc_seconds(value: datetime) -> int:
    """Use integral UTC seconds for ordering across connections and restarts."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Scheduler time requires a timezone")
    return int(value.timestamp())


def _field(text: str, low: int, high: int) -> frozenset[int]:
    result = set()
    for part in text.split(","):
        match = _TERM.fullmatch(part)
        if match is None:
            raise ValueError("Invalid cron field")
        value, stride = match.groups()
        step = int(stride or "1")
        if step < 1 or step > high - low + 1:
            raise ValueError("Invalid cron step")
        if value == "*":
            start, end = low, high
        elif "-" in value:
            start, end = map(int, value.split("-"))
        elif stride:
            raise ValueError("Use */n or a-b/n for a cron step")
        else:
            start = end = int(value)
        if not low <= start <= end <= high:
            raise ValueError("Cron field outside its allowed range")
        result.update(range(start, end + 1, step))
    return frozenset(result)


@dataclass(frozen=True)
class Cron:
    """Five numeric fields. Sunday is 0 or 7. Restricted day fields use OR."""

    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    either_day: bool

    def after(self, now: int) -> int:
        """Find the first matching minute strictly later than the supplied time."""
        start = datetime.fromtimestamp(now, timezone.utc)
        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        # Even a February 29 schedule has a match within eight years across
        # a non-leap century. Never search forever for February 31.
        for _ in range(366 * 8 + 1):
            dom = day.day in self.days
            dow = (day.weekday() + 1) % 7 in self.weekdays
            matches = dom or dow if self.either_day else dom and dow
            if day.month in self.months and matches:
                for hour in self.hours:
                    for minute in self.minutes:
                        candidate = day.replace(hour=hour, minute=minute)
                        if candidate > start:
                            return utc_seconds(candidate)
            day += timedelta(days=1)
        raise ValueError("This cron expression has no matching date")


@lru_cache(maxsize=128)
def parse_cron(expression: str) -> Cron:
    """Parse a bounded numeric minute/hour/day/month/weekday expression."""
    if not isinstance(expression, str) or len(expression) > 256:
        raise ValueError("Expected a five-field UTC cron expression")
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("Expected five UTC cron fields")
    minute, hour, dom, month, dow = parts
    return Cron(
        tuple(sorted(_field(minute, 0, 59))),
        tuple(sorted(_field(hour, 0, 23))),
        _field(dom, 1, 31),
        _field(month, 1, 12),
        frozenset(value % 7 for value in _field(dow, 0, 7)),
        dom != "*" and dow != "*",
    )
