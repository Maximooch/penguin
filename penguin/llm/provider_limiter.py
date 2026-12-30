"""FIFO provider admission shared by clients, child trees and event loops."""

from __future__ import annotations

import asyncio
import json
import os
from collections import Counter, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cache, wraps
from threading import Lock
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypeVar

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

__all__ = [
    "ProviderQueueCancelled",
    "ProviderScheduler",
    "get_provider_scheduler",
    "limit_external_client",
    "scheduled_provider_request",
]

_DEFAULT_LIMIT = 10
_INIT_LOCK = Lock()
_P = ParamSpec("_P")
_R = TypeVar("_R")
_T = TypeVar("_T")


class ProviderQueueCancelled(asyncio.CancelledError):
    """Cancellation before dispatch has no provider lifecycle or usage."""


def _positive(value: Any, option: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{option} requires a positive integer")
    return value


def _limits(option: str) -> dict[str, int]:
    try:
        values = json.loads(os.environ.get(option, "{}"))
    except ValueError:
        raise ValueError(
            f"{option} requires a JSON object of provider limits"
        ) from None
    if not isinstance(values, dict) or any(not k.strip() for k in values):
        raise ValueError(f"{option} requires a JSON object of provider limits")
    return {k.strip().lower(): _positive(v, option) for k, v in values.items()}


@dataclass(frozen=True)
class _Scope:
    provider: str
    account: int | None

    @classmethod
    def for_client(cls, client: Any) -> _Scope:
        config = getattr(client, "model_config", None)
        name = getattr(config, "provider", None)
        preference = getattr(config, "client_preference", None)
        # A router bills all its upstream models to the same transport.
        if preference in ("openrouter", "link"):
            name = preference
        provider = name.strip().lower() if isinstance(name, str) else ""
        # Only an in-process discriminator is needed. Never retain credentials
        # or expose account identifiers. Implicit credentials share one bucket.
        key = getattr(config, "api_key", None)
        account = hash(key) if isinstance(key, str) and key else None
        return cls(provider or "default", account)


@dataclass(eq=False)
class _Ticket:
    scope: _Scope
    owner: asyncio.Task[Any] | None
    ready: asyncio.Future[None]

    def wake(self) -> None:
        """Deliver handoff only on the loop that created the waiter."""
        if not self.ready.done():
            self.ready.set_result(None)


class ProviderScheduler:
    """Limit physical requests, including all retries, independently of child slots.

    The oldest eligible ticket wins. Work on a saturated account does not block
    unrelated accounts. The lock is never held while awaiting a provider or task.
    """

    def __init__(
        self,
        limit: int = _DEFAULT_LIMIT,
        *,
        provider_limits: Mapping[str, int] | None = None,
        account_limits: Mapping[str, int] | None = None,
    ) -> None:
        self.limit = _positive(limit, "provider call limit")
        self._providers = {
            key.lower(): _positive(value, "provider limit")
            for key, value in (provider_limits or {}).items()
        }
        self._accounts = {
            key.lower(): _positive(value, "account limit")
            for key, value in (account_limits or {}).items()
        }
        self._lock = Lock()
        self._queue: deque[_Ticket] = deque()
        self._active: set[_Ticket] = set()

    @classmethod
    def from_environment(cls) -> ProviderScheduler:
        """Snapshot process policy once, before the first request."""
        try:
            limit = int(
                os.environ.get("PENGUIN_MAX_PROVIDER_CALLS", str(_DEFAULT_LIMIT))
            )
        except ValueError:
            raise ValueError("PENGUIN_MAX_PROVIDER_CALLS requires an integer") from None
        return cls(
            limit,
            provider_limits=_limits("PENGUIN_PROVIDER_LIMITS"),
            account_limits=_limits("PENGUIN_PROVIDER_ACCOUNT_LIMITS"),
        )

    def stats(self, client: Any | None = None) -> dict[str, int]:
        """Return aggregate and optional per-client counts without route labels."""
        scope = _Scope.for_client(client) if client is not None else None
        with self._lock:
            self._advance()
            counts = {
                "limit": self.limit,
                "active": len(self._active),
                "queued": len(self._queue),
                "available": self.limit - len(self._active),
            }
            if scope:
                counts.update(
                    provider_limit=self._providers.get(scope.provider, self.limit),
                    account_limit=self._accounts.get(scope.provider, self.limit),
                )
                for label, tickets in (
                    ("active", self._active),
                    ("queued", self._queue),
                ):
                    counts[f"provider_{label}"] = sum(
                        t.scope.provider == scope.provider for t in tickets
                    )
                    counts[f"account_{label}"] = sum(t.scope == scope for t in tickets)
            return counts

    def _advance(self, arriving: _Ticket | None = None) -> None:
        """Grant capacity under the lock, reclaiming abandoned loop handoffs."""
        self._active = {t for t in self._active if not t.ready.get_loop().is_closed()}
        if not self._queue or len(self._active) == self.limit:
            return
        providers = Counter(t.scope.provider for t in self._active)
        accounts = Counter(t.scope for t in self._active)
        waiting: deque[_Ticket] = deque()
        while self._queue and len(self._active) < self.limit:
            ticket = self._queue.popleft()
            loop = ticket.ready.get_loop()
            if loop.is_closed() or ticket.ready.cancelled():
                continue
            scope = ticket.scope
            provider = scope.provider
            if providers[provider] >= self._providers.get(
                provider, self.limit
            ) or accounts[scope] >= self._accounts.get(provider, self.limit):
                waiting.append(ticket)
                continue
            if ticket is not arriving:
                try:
                    loop.call_soon_threadsafe(ticket.wake)
                except RuntimeError:
                    # A loop can close between is_closed() and dispatch.
                    continue
            self._active.add(ticket)
            providers[provider] += 1
            accounts[scope] += 1
        waiting.extend(self._queue)
        self._queue = waiting

    @asynccontextmanager
    async def slot(self, client: Any) -> AsyncIterator[None]:
        """Return a queued or granted slot on cancellation, including handoff races."""
        ticket = _Ticket(
            _Scope.for_client(client),
            asyncio.current_task(),
            asyncio.get_running_loop().create_future(),
        )
        with self._lock:
            self._queue.append(ticket)
            self._advance(ticket)
            immediate = ticket in self._active
            if (
                not immediate
                and ticket.owner is not None
                and any(t.owner is ticket.owner for t in self._active)
            ):
                self._queue.remove(ticket)
                raise RuntimeError(
                    "A nested provider request cannot wait on its own active stream. "
                    "Start it after the stream finishes."
                )
        try:
            if not immediate:
                try:
                    await ticket.ready
                except asyncio.CancelledError as exc:
                    raise ProviderQueueCancelled(*exc.args) from exc
            yield
        finally:
            with self._lock:
                if ticket in self._active:
                    self._active.remove(ticket)
                elif ticket in self._queue:
                    self._queue.remove(ticket)
                self._advance()


@cache
def _process_scheduler(pid: int) -> ProviderScheduler:
    return ProviderScheduler.from_environment()


def get_provider_scheduler() -> ProviderScheduler:
    """Share one scheduler even when the first callers are on different loops."""
    with _INIT_LOCK:
        return _process_scheduler(os.getpid())


def scheduled_provider_request(
    method: Callable[Concatenate[_T, _P], Awaitable[_R]],
) -> Callable[Concatenate[_T, _P], Awaitable[_R]]:
    """Admit direct API calls and mark the method for Engine dispatch."""

    @wraps(method)
    async def invoke(client: _T, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        async with get_provider_scheduler().slot(client):
            return await method(client, *args, **kwargs)

    setattr(invoke, "_penguin_provider_admission", True)
    return invoke


@asynccontextmanager
async def limit_external_client(client: Any) -> AsyncIterator[None]:
    """Admit injected or legacy clients without double-charging APIClient."""
    getter = getattr(client, "get_response_result", None)
    if getattr(getter, "_penguin_provider_admission", False) is True:
        yield
    else:
        async with get_provider_scheduler().slot(client):
            yield
