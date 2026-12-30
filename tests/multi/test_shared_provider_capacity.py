"""Independent agent executors must share physical provider capacity."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.llm import provider_limiter
from penguin.llm.provider_limiter import ProviderScheduler
from penguin.llm.runtime import call_with_retry
from penguin.multi.executor import AgentExecutor


class _Provider:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.finished: list[str] = []
        self.active = 0
        self.peak = 0
        self.release = asyncio.Event()

    async def get_response(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        label = messages[0]["content"]
        self.started.append(label)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await self.release.wait()
            self.finished.append(label)
            return label
        finally:
            self.active -= 1

    async def process(self, *, agent_id: str, **kwargs: Any) -> str:
        # Every request uses a different injected provider client.
        return await call_with_retry(
            api_client=SimpleNamespace(get_response=self.get_response),
            messages=[{"role": "user", "content": agent_id}],
            streaming=False,
            stream_callback=None,
            extra_kwargs={},
        )


async def _queued(scheduler: ProviderScheduler, count: int) -> None:
    async with asyncio.timeout(5):
        while scheduler.stats()["queued"] != count:
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_two_cores_ten_children_share_three_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    scheduler = ProviderScheduler(3)
    monkeypatch.setattr(provider_limiter, "get_provider_scheduler", lambda: scheduler)
    trees = [AgentExecutor(provider, max_concurrent=10) for _ in range(2)]
    names = [f"child-{i}" for i in range(10)]
    try:
        for i, name in enumerate(names):
            await trees[i % 2].spawn_agent(name, "work")
        await _queued(scheduler, 7)
        for tree in trees:
            stats = tree.get_stats()
            assert stats["provider_scheduler"] == {
                "limit": 3,
                "queued": 7,
                "active": 3,
                "available": 0,
            }
            assert stats["scheduler"]["running"] == 5
        assert provider.started == names[:3]
        provider.release.set()
        results = await asyncio.wait_for(
            asyncio.gather(*(t.wait_for_all() for t in trees)), 5
        )
        assert results[0] | results[1] == {name: name for name in names}
        assert provider.started == names
        assert provider.peak == 3
        assert scheduler.stats()["available"] == 3
    finally:
        provider.release.set()
        await asyncio.gather(*(t.shutdown() for t in trees))


@pytest.mark.asyncio
async def test_shutdown_with_queued_and_active_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider()
    scheduler = ProviderScheduler(1)
    monkeypatch.setattr(provider_limiter, "get_provider_scheduler", lambda: scheduler)
    tree = AgentExecutor(provider, max_concurrent=3)
    for name in ["a", "b", "c"]:
        await tree.spawn_agent(name, "work")
    await _queued(scheduler, 2)
    await asyncio.wait_for(tree.shutdown(), 5)
    assert provider.started == ["a"]
    assert provider.active == 0
    assert not provider.finished
    assert scheduler.stats()["queued"] == 0
    assert scheduler.stats()["available"] == 1
    for name in ["a", "b", "c"]:
        assert tree.get_status(name)["state"] == "cancelled"


@pytest.mark.asyncio
async def test_nested_child_can_take_the_only_slot_between_parent_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = ProviderScheduler(1)
    monkeypatch.setattr(provider_limiter, "get_provider_scheduler", lambda: scheduler)
    provider = _Provider()
    provider.release.set()

    async def process(*, agent_id: str, **kwargs: Any) -> str:
        response = await provider.process(agent_id=agent_id)
        if agent_id == "parent":
            assert scheduler.stats()["active"] == 0
            await tree.spawn_agent("child", "subtask")
            assert await tree.wait_for("child", timeout=3) == "child"
            return await provider.process(agent_id="continuation")
        return response

    tree = AgentExecutor(SimpleNamespace(process=process), max_concurrent=1)
    try:
        await tree.spawn_agent("parent", "work")
        assert await tree.wait_for("parent", timeout=5) == "continuation"
        assert provider.finished == ["parent", "child", "continuation"]
        assert provider.peak == 1
    finally:
        await tree.shutdown()
