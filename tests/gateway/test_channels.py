"""Routing, provider fault, lifecycle and transport contract tests."""

from __future__ import annotations

import asyncio
import gc
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from penguin.gateway.channels import (
    DeliveryConfig,
    GatewayError,
    InboundContext,
    MCPAdapter,
    OutboundMessage,
    SendResult,
    WebhookAdapter,
)
from penguin.gateway.dispatch import Dispatcher
from penguin.system.execution_context import get_current_execution_context
from penguin.system.message_bus import MessageBus
from penguin.system.task_cancellation import preserve_cancellation
from penguin.web.services.gateway_activity import transcript

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "payload",
    [
        {"text": "hello"},
        {"event": {"text": "hello"}},
        {"content": "hello"},
        {"message": "hello", "agent_id": "default"},
    ],
)
def test_webhook_formats(payload: dict[str, Any]) -> None:
    assert WebhookAdapter.normalize(payload) == InboundContext(text="hello")


@pytest.mark.parametrize(
    "payload",
    [
        {"text": "  "},
        {"text": "foo", "session_id": "../other"},
        {"text": "foo", "agent_id": "path/to/other"},
        {"event": ["bad"]},
        {"event": {"bot_id": "B", "text": "x"}},
        {"author": {"bot": True}, "content": "loop"},
    ],
)
def test_invalid_webhook(payload: dict[str, Any]) -> None:
    with pytest.raises((ValidationError, GatewayError)):
        WebhookAdapter.normalize(payload)


async def test_thread_isolation_and_restart(
    dispatcher: Dispatcher, core: Any, project: Path
) -> None:
    request = InboundContext(text="hi", session_id="abc")
    result = await dispatcher.request("cli", request)
    assert result.text == "Reply to hi"
    assert dispatcher.session_id("webhook", request) != result.session_id
    assert dispatcher.session_id("job", request) != dispatcher.session_id(
        "job", request
    )
    assert (
        Dispatcher(core, project.parent, MessageBus()).session_id("cli", request)
        != result.session_id
    )
    after_restart = Dispatcher(core, project, MessageBus())
    assert after_restart.session_id("cli", request) == result.session_id
    again = InboundContext(text="again", session_id=result.session_id)
    assert (await after_restart.request("cli", again)).session_id == result.session_id
    for channel, agent in [("webhook", "default"), ("cli", "qa")]:
        with pytest.raises(GatewayError, match="another channel"):
            await dispatcher.request(
                channel, again.model_copy(update={"agent_id": agent})
            )
    assert core.process.await_count == 2
    with pytest.raises(GatewayError, match="Unknown channel"):
        await dispatcher.request("missing", request)
    with pytest.raises(GatewayError, match="registered"):
        await dispatcher.request("cli", InboundContext(text="hi", agent_id="missing"))


async def test_missing_model_and_unknown_agent_are_reported_before_execution(
    dispatcher: Dispatcher, core: Any
) -> None:
    core.api_client = None
    core.engine.get_agent("default").api_client = None
    with pytest.raises(GatewayError) as error:
        await dispatcher.request("cli", InboundContext(text="ask"))
    assert error.value.code == "NO_MODEL"
    assert not dispatcher.active
    core.engine = None
    with pytest.raises(GatewayError) as error:
        await dispatcher.request("cli", InboundContext(text="ask"))
    assert error.value.code == "UNKNOWN_AGENT"
    core.process.assert_not_awaited()


async def test_session_gate_and_cancellation(dispatcher: Dispatcher, core: Any) -> None:
    """Block one request. Other sessions run, same-session messages queue."""
    entered = asyncio.Event()
    first = InboundContext(text="one", session_id="same")

    async def fake(**kwargs: Any) -> dict[str, Any]:
        scope = get_current_execution_context()
        assert scope and scope.session_id == kwargs["conversation_id"]
        assert preserve_cancellation.get()
        if kwargs["input_data"]["text"] == "one":
            entered.set()
            await asyncio.Future()
        if kwargs["input_data"]["text"] == "other":
            assert scope.permission_mode == "read_only" and not scope.subagents_enabled
        return {"assistant_response": "done"}

    core.process.side_effect = fake
    blocked = asyncio.create_task(dispatcher.request("cli", first))
    await asyncio.wait_for(entered.wait(), timeout=2)
    second = asyncio.create_task(
        dispatcher.request("cli", InboundContext(text="two", session_id="same"))
    )
    await asyncio.sleep(0)
    assert core.process.await_count == 1
    assert (
        await dispatcher.request("webhook", InboundContext(text="other"))
    ).text == "done"
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked
    assert (await second).text == "done"
    assert not dispatcher.active
    assert not preserve_cancellation.get()
    assert get_current_execution_context() is None


async def test_idle_session_gates_are_released(
    dispatcher: Dispatcher, core: Any
) -> None:
    for _ in range(20):
        await dispatcher.request("cli", InboundContext(text="one off"))
    gc.collect()
    assert not core._opencode_request_gates


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("provider failed"),
        {"assistant_response": "partial", "status": "disconnected"},
        {"assistant_response": "partial", "status": "incomplete"},
        {"assistant_response": "partial", "status": "provider_recoverable_error"},
        {"assistant_response": "partial", "status": "iterations_exceeded"},
        {"assistant_response": "partial", "status": "budget_limited"},
        {"assistant_response": "partial", "status": "repeated_response"},
        {"assistant_response": "partial", "status": "pending_review"},
        {"assistant_response": "partial", "status": "unknown_state"},
        {"assistant_response": "partial", "error": "provider fault"},
        {"assistant_response": "", "status": "completed"},
        {"assistant_response": "partial", "recoverable": True},
        {"assistant_response": "partial", "aborted": True},
    ],
)
async def test_failure_is_not_replayed_and_next_turn_runs(
    failure: Any, dispatcher: Dispatcher, core: Any
) -> None:
    async def fail(**kwargs: Any) -> Any:
        return failure

    request = InboundContext(text="once", session_id="fixed")
    original = core.process.side_effect
    core.process.side_effect = fail
    with pytest.raises(GatewayError):
        await dispatcher.request("cli", request)
    core.process.side_effect = original
    assert not dispatcher.active
    assert (await dispatcher.request("cli", request)).text == "Reply to once"
    assert core.process.await_count == 2


async def test_lifetime_rollback_and_plugin(dispatcher: Dispatcher) -> None:
    plugin = AsyncMock()
    plugin.start.side_effect = OSError("failed startup")
    dispatcher.register("custom", plugin)
    with pytest.raises(ValueError):
        dispatcher.register("custom", plugin)
    with pytest.raises(OSError, match="failed startup"):
        await dispatcher.start()
    assert dispatcher.channels["webhook"].client is None
    plugin.start.side_effect = None
    dispatcher.register("mcp", MCPAdapter())
    await dispatcher.start()
    plugin.send.return_value = SendResult(delivered=False)
    with pytest.raises(GatewayError, match="No channel reply"):
        await dispatcher.request("custom", InboundContext(text="test"))
    assert (await dispatcher.request("mcp", InboundContext(text="test"))).text
    await dispatcher.stop()
    plugin.stop.assert_awaited_once()


async def test_push_delivery_and_request_only_channels(dispatcher: Dispatcher) -> None:
    plugin = AsyncMock()
    plugin.send.return_value = SendResult(delivered=True)
    dispatcher.register("custom", plugin)
    dispatcher.register("mcp", MCPAdapter())
    reply = await dispatcher.request("custom", InboundContext(text="test"))
    assert reply.text == "Reply to test"
    for name in ("mcp", "webhook", "unknown"):
        with pytest.raises(GatewayError, match="request-only"):
            await dispatcher.deliver(
                reply, DeliveryConfig(channel="channel", target=name)
            )
    await dispatcher.deliver(reply, DeliveryConfig(channel="channel", target="custom"))
    assert plugin.send.await_count == 2
    assert plugin.send.await_args.args[0].target == "custom"
    assert reply.target is None


async def test_cli_subscriptions_exclude_direct_replies_and_bound_slow_clients(
    dispatcher: Dispatcher,
) -> None:
    spec = DeliveryConfig(channel="channel", target="cli")
    job = OutboundMessage(
        session_id="job-id", agent_id="qa", text="Done", job_id="pulse"
    )
    with dispatcher.cli.subscribe() as slow:
        await dispatcher.request("cli", InboundContext(text="private"))
        assert slow.empty()
        for _ in range(slow.maxsize):
            await dispatcher.deliver(job, spec)
        with pytest.raises(GatewayError, match="acknowledged"):
            await dispatcher.deliver(job, spec)
        with dispatcher.cli.subscribe() as live:
            await dispatcher.deliver(job, spec)
            assert live.get_nowait()["job_id"] == "pulse"
        assert slow.full()
    assert not dispatcher.cli._listeners
    with pytest.raises(GatewayError, match="acknowledged"):
        await dispatcher.deliver(job, spec)


async def test_session_and_human_delivery(dispatcher: Dispatcher, core: Any) -> None:
    result = OutboundMessage(
        session_id="job-run", text="Done", agent_id="qa", job_id="test"
    )
    with pytest.raises(GatewayError, match="human"):
        await dispatcher.deliver(result, DeliveryConfig())
    received = []
    dispatcher.bus.register_handler("human", received.append)
    await dispatcher.deliver(result, DeliveryConfig())
    assert received[0].content == "Done"
    with pytest.raises(GatewayError, match="session not found"):
        await dispatcher.deliver(
            result, DeliveryConfig(channel="session", target="missing")
        )
    manager = core.conversation_manager.session_manager
    target = manager.create_session()
    previous = manager.create_session()
    await dispatcher.deliver(
        result, DeliveryConfig(channel="session", target=target.id)
    )
    assert manager.current_session is previous
    assert target.messages[-1].metadata["source_session"] == "job-run"
    assert transcript(core, target.id)[-1]["text"] == "Done"
    core.process.assert_not_awaited()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"channel": "human", "target": "a"},
        {"channel": "session"},
        {"channel": "channel"},
        {"channel": "webhook", "target": "https://example.com"},
        {"channel": "webhook", "target": "x-y"},
    ],
)
def test_invalid_destinations(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DeliveryConfig(**kwargs)


async def test_callback_is_operator_owned_and_never_follows_redirects(
    dispatcher: Dispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = OutboundMessage(session_id="one", text="Done", agent_id="qa")
    adapter = dispatcher.channels["webhook"]
    assert isinstance(adapter, WebhookAdapter)
    delivery = DeliveryConfig(channel="webhook", target="ops")
    with pytest.raises(GatewayError, match="offline"):
        await dispatcher.deliver(result, delivery)
    calls = []

    def relay(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), json.loads(request.content)))
        return httpx.Response(
            204 if len(calls) == 1 else 302, headers={"Location": "https://other.test"}
        )

    adapter.client = httpx.AsyncClient(transport=httpx.MockTransport(relay))
    monkeypatch.setenv("PENGUIN_WEBHOOK_URL_OPS", "http://example.test/")
    with pytest.raises(GatewayError, match="HTTPS"):
        await dispatcher.deliver(result, delivery)
    monkeypatch.setenv("PENGUIN_WEBHOOK_URL_OPS", "https://example.test/submit")
    await dispatcher.deliver(result, delivery)
    with pytest.raises(GatewayError, match="delivery failed"):
        await dispatcher.deliver(result, delivery)
    assert len(calls) == 2 and all(
        url == "https://example.test/submit" for url, _ in calls
    )
    assert calls[0][1]["text"] == "Done" and "target" not in calls[0][1]
    await adapter.stop()
