"""Cross-host GitHub replay reservations bound to one local SQLite queue."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from .web_admission import AdmissionUnavailable

if TYPE_CHECKING:
    from .web_redis import RedisAdmission

__all__ = ["reserve_delivery"]

# A lost response can only be reconciled by this queue with the same delivery,
# operation and authenticated job. MSET publishes both permanent keys together.
_RESERVE = """
local first = redis.call('GET', KEYS[1])
if #KEYS == 1 then
    if first then return 0 end
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
    return 1
end
local second = redis.call('GET', KEYS[2])
if first or second then
    if first == ARGV[1] and second == ARGV[1] then return 1 end
    return 0
end
redis.call('MSET', KEYS[1], ARGV[1], KEYS[2], ARGV[1])
return 1
"""


def reserve_delivery(
    backend: RedisAdmission,
    *,
    queue: str,
    delivery: str,
    operation: str | None,
    job: str | None,
    ttl: int,
) -> bool:
    """Only hashed IDs and a queue-specific proof leave the application host."""
    keys = ["github:delivery:" + delivery]
    if operation:
        keys.append("github:action:" + operation)
    payload = f"{queue}\0{delivery}\0{operation or ''}\0{job or ''}"
    proof = hashlib.sha256(payload.encode()).hexdigest()
    result = backend.execute(_RESERVE, keys, [proof, ttl])
    if result not in {0, 1}:
        raise AdmissionUnavailable("Invalid shared delivery receipt")
    return result == 1
