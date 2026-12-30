"""Atomic fixed-window request counters for one profile or a Redis deployment."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .web_admission import AdmissionUnavailable, admission_write

if TYPE_CHECKING:
    from .web_redis import RedisAdmission

__all__ = ["Bucket", "attempt"]

_MAX_LOCAL_COUNTERS = 100_000

# Fetch and validate every counter before modifying any. Use the shared clock
# and absolute UTC boundaries so two hosts agree even if their local clocks differ.
_DEBIT = """
local now = tonumber(redis.call('TIME')[1])
local delay = 0
local counts = {}
local resets = {}
for i,key in ipairs(KEYS) do
    local period = tonumber(ARGV[2*i-1])
    local limit = tonumber(ARGV[2*i])
    local count = tonumber(redis.call('GET', key) or '0')
    if not count or count < 0 or count ~= math.floor(count) then return -1 end
    counts[i] = count
    resets[i] = now - now % period + period
    if count >= limit then delay = math.max(delay, resets[i]-now) end
end
if delay > 0 then return delay end
for i,key in ipairs(KEYS) do
    redis.call('SET', key, counts[i]+1, 'EXAT', resets[i])
end
return 0
"""


@dataclass(frozen=True, slots=True)
class Bucket:
    """A hashed principal and rule with a maximum per clock period."""

    digest: str
    period: int
    limit: int


def _local(buckets: tuple[Bucket, ...]) -> int:
    with admission_write() as db:
        now = int(time.time())
        db.execute("""CREATE TABLE IF NOT EXISTS request_limits (
            bucket TEXT PRIMARY KEY, used INTEGER NOT NULL, resets INTEGER NOT NULL
        )""")
        db.execute("""CREATE INDEX IF NOT EXISTS request_limit_expiry
                      ON request_limits(resets)""")
        db.execute("DELETE FROM request_limits WHERE resets<=?", (now,))
        pending: list[tuple[str, int, int]] = []
        additions = delay = 0
        for bucket in buckets:
            row = db.execute(
                "SELECT used, resets FROM request_limits WHERE bucket=?",
                (bucket.digest,),
            ).fetchone()
            if row is None:
                used = 0
                resets = now - now % bucket.period + bucket.period
                additions += 1
            else:
                used, resets = row
                if type(used) is not int or used < 1 or type(resets) is not int:
                    raise AdmissionUnavailable("Invalid quota state")
            if used >= bucket.limit:
                delay = max(delay, resets - now)
            pending.append((bucket.digest, used + 1, resets))
        if delay:
            return delay
        if additions:
            total = db.execute("SELECT count(*) FROM request_limits").fetchone()[0]
            if total + additions > _MAX_LOCAL_COUNTERS:
                raise AdmissionUnavailable("Quota store full")
        db.executemany(
            """INSERT INTO request_limits VALUES(?, ?, ?)
               ON CONFLICT(bucket) DO UPDATE SET used=excluded.used""",
            pending,
        )
        return 0


def attempt(buckets: tuple[Bucket, ...], backend: RedisAdmission | None) -> int:
    """Debit all applicable counters or none. A positive result is Retry-After."""
    if not buckets:
        return 0
    if backend is None:
        return _local(buckets)
    keys = ["quota:" + bucket.digest for bucket in buckets]
    args = [value for bucket in buckets for value in (bucket.period, bucket.limit)]
    delay = backend.execute(_DEBIT, keys, args)
    if not 0 <= delay <= max(bucket.period for bucket in buckets):
        raise AdmissionUnavailable("Invalid quota result")
    return delay
