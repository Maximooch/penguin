"""State transitions and thread ownership on Penguin's two event buses."""

from __future__ import annotations

import asyncio
from threading import get_ident
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from penguin.cli.display_events import display_subscriptions
from penguin.cli.events import EventBus as DisplayBus
from penguin.core_runtime.state_facade import StateCoreFacade
from penguin.utils.events import EventBus, EventPriority


@pytest.mark.asyncio
async def test_system_handler_can_await_nested_publication() -> None:
    bus = EventBus()
    seen = []

    async def outer(data: int) -> None:
        seen.append(("begin", data))
        await bus.publish("inner", data)
        seen.append(("end", data))

    def inner(data: int) -> None:
        seen.append(("inner", data))

    bus.subscribe("outer", outer)
    bus.subscribe("inner", inner)
    await asyncio.wait_for(bus.publish("outer", 1), 2)
    assert seen == [("begin", 1), ("inner", 1), ("end", 1)]


@pytest.mark.asyncio
async def test_in_flight_snapshot_survives_reentrant_registry_changes() -> None:
    bus = EventBus()
    seen = []

    def add(data: int) -> None:
        seen.append(("added", data))

    def remove(data: int) -> None:
        seen.append(("removed", data))

    async def replace(data: int) -> None:
        seen.append(("first", data))
        bus.unsubscribe("job", replace)
        bus.unsubscribe("job", remove)
        bus.subscribe("job", add, EventPriority.LOW)
        await bus.publish("job", data + 1)

    bus.subscribe("job", remove, EventPriority.LOW)
    bus.subscribe("job", replace, EventPriority.HIGH)
    await asyncio.wait_for(bus.publish("job", 1), 2)
    assert seen == [("first", 1), ("added", 2), ("removed", 1)]
    assert bus.get_subscriber_count("job") == 1


@pytest.mark.asyncio
async def test_slow_handler_does_not_block_others_or_hold_the_registry() -> None:
    bus = EventBus()
    started = asyncio.Event()
    done = asyncio.Event()

    async def slow(_: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    def fast(_: Any) -> None:
        done.set()

    bus.subscribe("slow", slow)
    task = asyncio.create_task(bus.publish("slow"))
    await asyncio.wait_for(started.wait(), 2)
    try:
        await asyncio.to_thread(bus.subscribe, "fast", fast)
        await asyncio.wait_for(bus.publish("fast"), 2)
        assert done.is_set()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert bus.get_subscriber_count("fast") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("display", [True, False])
async def test_wrapped_awaitable_is_awaited_before_the_next_handler(
    display: bool,
) -> None:
    bus = DisplayBus() if display else EventBus()
    seen = []

    async def finish() -> None:
        await asyncio.sleep(0)
        seen.append("awaited")

    def begin(*args: Any) -> Any:
        return finish()

    def broken(*args: Any) -> None:
        raise ValueError("test failure")

    def last(*args: Any) -> None:
        seen.append("last")

    for fn in (begin, broken, last):
        bus.subscribe("update", fn)
    if display:
        await bus.emit("update", {})
    else:
        await bus.publish("update", {})
    assert seen == ["awaited", "last"]


@pytest.mark.asyncio
async def test_cli_subscriber_changes_apply_to_the_next_emit() -> None:
    bus = DisplayBus()
    seen = []
    owner = get_ident()

    def first(kind: str, _: Any) -> None:
        seen.append(("first", get_ident()))
        bus.unsubscribe(kind, first)
        bus.subscribe(kind, last)

    def second(*args: Any) -> None:
        seen.append(("second", get_ident()))

    def last(*args: Any) -> None:
        seen.append(("last", get_ident()))

    bus.subscribe("stream_chunk", first)
    bus.subscribe("stream_chunk", second)
    await bus.emit("stream_chunk", {})
    await bus.emit("stream_chunk", {})
    assert seen == [(name, owner) for name in ("first", "second", "second", "last")]


class _Core(StateCoreFacade):
    def __init__(self) -> None:
        self.progress_callbacks = []


def _display() -> Any:
    events = []
    manager = SimpleNamespace()
    for key in ("stream_chunk", "message", "status", "tool", "error"):
        setattr(
            manager,
            f"handle_{key}_event",
            lambda event, _: events.append((event, get_ident())),
        )
    return SimpleNamespace(
        core=_Core(),
        _event_bus=DisplayBus(),
        event_manager=manager,
        events=events,
        on_progress_update=lambda *_: events.append(("progress", get_ident())),
    )


@pytest.mark.asyncio
async def test_cross_thread_display_and_progress_return_to_chat_loop() -> None:
    cli = _display()
    owner = get_ident()

    def worker() -> None:
        asyncio.run(cli._event_bus.emit("stream_chunk", {"content": "one"}))
        cli.core.notify_progress(1, 2)

    for _ in range(2):
        with display_subscriptions(cli):
            await asyncio.to_thread(worker)
            await asyncio.sleep(0)
        assert not cli.core.progress_callbacks
        assert not any(cli._event_bus.subscribers.values())
    assert cli.events == [("stream_chunk", owner), ("progress", owner)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_chat_loop_always_detaches_and_ignores_stale_handlers(
    error: type,
) -> None:
    from penguin.cli.cli import PenguinCLI

    cli = _display()
    stale = []

    async def chat() -> None:
        stale.extend(cli._event_bus.subscribers["message"])
        raise error()

    cli._run_chat_loop = chat
    with pytest.raises(error):
        await PenguinCLI.chat_loop(cli)
    assert not cli.core.progress_callbacks
    assert not any(cli._event_bus.subscribers.values())
    stale[0]("message", {})
    assert not cli.events


@pytest.mark.asyncio
async def test_partial_setup_failure_releases_registrations() -> None:
    cli = _display()
    cli.core.register_progress_callback = Mock(side_effect=ValueError("no display"))
    with pytest.raises(ValueError, match="no display"), display_subscriptions(cli):
        pytest.fail("Entered after failed setup")
    assert not any(cli._event_bus.subscribers.values())
