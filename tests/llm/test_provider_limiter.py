"""Provider admission must survive concurrency, cancellation and retries."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.llm import provider_limiter
from penguin.llm.contracts import ErrorCategory, LLMError, LLMProviderError
from penguin.llm.provider_limiter import ProviderScheduler
from penguin.llm.retry import ProviderRetryPolicy
from penguin.llm.runtime import call_with_retry

from .test_provider_request_state import _client, _completion


def _fake(provider: str = "fake", key: str | None = None) -> Any:
    return SimpleNamespace(
        model_config=SimpleNamespace(provider=provider, api_key=key),
        get_response=AsyncMock(return_value="done"),
    )


async def _run(client: Any, **options: Any) -> str:
    return await call_with_retry(
        api_client=client,
        messages=[{"role": "user", "content": "work"}],
        streaming=False,
        stream_callback=None,
        extra_kwargs={},
        **options,
    )


def _install(monkeypatch: pytest.MonkeyPatch, limit: int) -> ProviderScheduler:
    scheduler = ProviderScheduler(limit)
    monkeypatch.setattr(provider_limiter, "get_provider_scheduler", lambda: scheduler)
    return scheduler


@pytest.mark.asyncio
async def test_saturated_account_does_not_block_other_eligible_requests() -> None:
    scheduler = ProviderScheduler(
        3, provider_limits={"fake": 2}, account_limits={"fake": 1}
    )
    first, second, third = (_fake(key=key) for key in ["alpha", "beta", "gamma"])
    other = _fake("other")
    entered = []
    release = asyncio.Event()

    async def run(label: str, client: Any) -> None:
        async with scheduler.slot(client):
            entered.append(label)
            await release.wait()

    tasks = [
        asyncio.create_task(run(label, client))
        for label, client in [
            ("a", first),
            ("b", first),
            ("c", second),
            ("d", third),
            ("e", other),
        ]
    ]
    try:
        await asyncio.sleep(0)
        assert entered == ["a", "c", "e"]
        stats = scheduler.stats(first)
        assert stats["provider_queued"] == 2 and stats["provider_active"] == 2
        assert stats["account_queued"] == 1 and stats["account_active"] == 1
        assert "alpha" not in repr(stats) and "fake" not in repr(stats)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 3)
    assert entered == ["a", "c", "e", "b", "d"]
    assert scheduler.stats() == {"limit": 3, "available": 3, "active": 0, "queued": 0}


@pytest.mark.asyncio
async def test_routed_models_share_the_same_billing_transport() -> None:
    scheduler = ProviderScheduler(3, provider_limits={"openrouter": 1})
    first, second = _fake("one"), _fake("two")
    for client in (first, second):
        client.model_config.client_preference = "openrouter"
    async with scheduler.slot(first):
        assert scheduler.stats(second)["account_active"] == 1
        assert scheduler.stats(second)["provider_limit"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("after_grant", [False, True])
async def test_waiter_cancellation_never_dispatches_or_reuses_previous_usage(
    monkeypatch: pytest.MonkeyPatch, after_grant: bool
) -> None:
    scheduler = _install(monkeypatch, 1)
    client = _fake()
    client.client_handler = SimpleNamespace(
        get_last_usage=Mock(return_value={"cost": 88})
    )
    observed = Mock()
    async with scheduler.slot(_fake()):
        waiter = asyncio.create_task(_run(client, usage_callback=observed))
        await asyncio.sleep(0)
        assert scheduler.stats()["queued"] == 1
        if not after_grant:
            waiter.cancel()
    if after_grant:
        waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert scheduler.stats()["available"] == 1
    client.get_response.assert_not_awaited()
    observed.assert_not_called()
    client.client_handler.get_last_usage.assert_not_called()
    assert await _run(client) == "done"


@pytest.mark.asyncio
async def test_direct_api_and_engine_share_capacity_without_double_charging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _install(monkeypatch, 1)
    client = _client(monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def create(**_: Any) -> Any:
        calls.append("sdk")
        assert scheduler.stats()["active"] == 1
        entered.set()
        await release.wait()
        return _completion("ok", 2)

    monkeypatch.setattr(client.client_handler.client.chat.completions, "create", create)
    direct = asyncio.create_task(
        client.get_response_result([{"role": "user", "content": "work"}], stream=False)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        engine = asyncio.create_task(_run(client))
        await asyncio.sleep(0)
        assert calls == ["sdk"] and scheduler.stats()["queued"] == 1
    finally:
        release.set()
    assert (await direct).text == "ok"
    assert await asyncio.wait_for(engine, 3) == "ok"
    assert calls == ["sdk", "sdk"] and scheduler.stats()["available"] == 1


@pytest.mark.asyncio
async def test_retry_releases_capacity_before_observers_and_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _install(monkeypatch, 1)
    client = _fake()
    failure = LLMProviderError(
        LLMError(category=ErrorCategory.TIMEOUT, message="synthetic", retryable=True)
    )
    client.get_response.side_effect = [failure, "recovered"]
    usage = []

    async def sleep(_: float) -> None:
        assert scheduler.stats()["available"] == 1
        assert await _run(_fake()) == "done"

    result = await _run(
        client,
        retry_policy=ProviderRetryPolicy(max_retries=1),
        sleep=sleep,
        usage_callback=lambda _: usage.append(scheduler.stats()["active"]),
    )
    assert result == "recovered"
    assert client.get_response.await_count == 2
    assert usage == [0, 0]


@pytest.mark.asyncio
async def test_cancelled_in_flight_and_raised_errors_release_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _install(monkeypatch, 1)
    started = asyncio.Event()
    stopped = asyncio.Event()
    client = _fake()

    async def block(*_: Any, **kwargs: Any) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    client.get_response.side_effect = block
    task = asyncio.create_task(_run(client))
    await asyncio.wait_for(started.wait(), 3)
    successor = asyncio.create_task(_run(_fake()))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert await asyncio.wait_for(successor, 3) == "done"
    client.get_response.side_effect = ValueError("bad adapter")
    with pytest.raises(ValueError, match="bad adapter"):
        await _run(client)
    assert scheduler.stats()["available"] == 1


@pytest.mark.asyncio
async def test_a_stream_callback_cannot_wait_on_its_own_only_slot() -> None:
    scheduler = ProviderScheduler(1)
    async with scheduler.slot(_fake()):
        with pytest.raises(RuntimeError, match="active stream"):
            async with scheduler.slot(_fake()):
                pytest.fail("Exceeded the limit")
    assert scheduler.stats()["queued"] == 0


@pytest.mark.asyncio
async def test_handoff_to_a_distinct_thread_and_event_loop() -> None:
    scheduler = ProviderScheduler(1)
    outer = asyncio.get_running_loop()
    waiting = asyncio.Event()
    entered = []

    async def worker() -> None:
        outer.call_soon_threadsafe(waiting.set)
        async with scheduler.slot(_fake()):
            entered.append(asyncio.get_running_loop())

    async def queued() -> None:
        while not scheduler.stats()["queued"]:
            await asyncio.sleep(0)

    async with scheduler.slot(_fake()):
        background = asyncio.create_task(
            asyncio.to_thread(lambda: asyncio.run(worker()))
        )
        await asyncio.wait_for(waiting.wait(), 5)
        await asyncio.wait_for(queued(), 5)
        assert not entered
    await asyncio.wait_for(background, 5)
    assert len(entered) == 1 and entered[0] is not outer
    assert scheduler.stats()["available"] == 1


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("PENGUIN_MAX_PROVIDER_CALLS", "0"),
        ("PENGUIN_MAX_PROVIDER_CALLS", "infinite"),
        ("PENGUIN_PROVIDER_LIMITS", "[]"),
        ("PENGUIN_PROVIDER_LIMITS", '{"fake":true}'),
        ("PENGUIN_PROVIDER_ACCOUNT_LIMITS", '{"fake":-1}'),
        ("PENGUIN_PROVIDER_ACCOUNT_LIMITS", "invalid json"),
    ],
)
def test_invalid_runtime_limits_are_rejected(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        ProviderScheduler.from_environment()
