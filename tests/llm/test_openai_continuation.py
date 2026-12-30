import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from penguin.llm.adapters.openai import OpenAIAdapter
from penguin.llm.codex_routing import CURRENT_CODEX_ROUTING, CodexRouting
from penguin.llm.model_config import ModelConfig
from penguin.llm.openai_continuation import Continuation, configure_native
from penguin.llm.openai_socket import exchange, steer_active

MODEL = "gpt-6.3-astra"
MESSAGES = [dict(role="user", content="run")]
RESULT = dict(role="tool", tool_call_id="c", name="test", content="ok")
OUTPUT = [
    dict(type="reasoning_deadline", deadline="2026-12-15T00:00:00Z"),
    dict(type="reasoning", encrypted_content="opaque"),
    dict(type="function_call", name="test", arguments="{}", call_id="c"),
]


@pytest.mark.asyncio
async def test_session_adapter(monkeypatch):
    monkeypatch.delenv("PENGUIN_OPENAI_COMPACT_THRESHOLD", raising=False)
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "http")
    adapter = OpenAIAdapter(
        ModelConfig(
            model=MODEL, provider="openai", api_key="fake", client_preference="native"
        )
    )
    monkeypatch.setattr(
        adapter, "_resolve_oauth_record_for_request", AsyncMock(return_value=None)
    )
    create = AsyncMock(
        side_effect=[
            dict(status="completed", output=OUTPUT),
            dict(
                status="completed",
                output=[
                    dict(
                        type="message", content=[dict(type="output_text", text="done")]
                    )
                ],
            ),
        ]
    )
    monkeypatch.setattr(adapter.client.responses, "create", create)
    state = Continuation()
    for messages in (MESSAGES, [*MESSAGES, RESULT]):
        token = CURRENT_CODEX_ROUTING.set(CodexRouting("session", continuation=state))
        try:
            await adapter.create_completion(messages)
        finally:
            CURRENT_CODEX_ROUTING.reset(token)
    first, second = [call.kwargs for call in create.await_args_list]
    assert not first["store"] and "context_management" not in first
    assert second["input"] == first["input"] + OUTPUT + [
        dict(type="function_call_output", call_id="c", output="ok")
    ]
    assert state.deadline == OUTPUT[0]["deadline"]


def test_compaction_and_isolation(monkeypatch):
    monkeypatch.setenv("PENGUIN_OPENAI_COMPACT_THRESHOLD", "100000")
    state = Continuation()
    body = dict(
        input=MESSAGES,
        model=MODEL,
        reasoning={"experimental": {"persistent": {"deadline": "24h"}}},
    )
    configure_native(body)
    first = state.prepare(body, MESSAGES, "a")
    first.commit(dict(status="incomplete", output=OUTPUT))
    assert not state.replay
    compact = dict(type="compaction", encrypted_content="compact")
    first.commit(dict(output=[compact, *OUTPUT]))
    assert state.replay == [compact, *OUTPUT]
    for owner, msg in [("b", MESSAGES), ("a", [dict(role="user", content="edited")])]:
        request = body.copy()
        state.prepare(request, [*msg, RESULT], owner)
        assert request["input"] == MESSAGES
    with pytest.raises(ValueError):
        state.prepare(body, [*MESSAGES, RESULT, RESULT], "a")
    state.prepare(body, [*MESSAGES, RESULT], "a", True)
    assert body["input"][-1]["type"] == "configuration_update"
    assert body["input"][-2]["call_id"] == "c"


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [True, False])
async def test_socket_steering(compact):
    queue = asyncio.Queue()

    async def events():
        yield dict(type="response.created", response=dict(id="r1"))
        yield dict(type="response.output_text.delta", delta="hi")
        if not compact:
            assert await queue.get() == dict(previous_response_id="r1", input="change")
            yield {
                "type": "response.steer.accepted",
                "steer": {"id": "s", "previous_response_id": "r1"},
            }
            yield dict(
                type="response.incomplete",
                response={"incomplete_details": {"reason": "steered"}},
            )
            yield dict(type="response.created", response=dict(id="r2"))
        yield dict(
            type="response.completed", response=dict(id="r1" if compact else "r2")
        )

    class Conn:
        def __aiter__(self):
            return events()

        async def steer(self, **kw):
            await queue.put(kw)

    @asynccontextmanager
    async def connect():
        conn = Conn()
        conn.response = SimpleNamespace(create=AsyncMock(), steer=conn.steer)
        yield conn

    async def callback(text, kind):
        assert steer_active("key", "change") is not compact

    body = dict(model=MODEL, input=MESSAGES)
    if compact:
        body["context_management"] = [{"type": "compaction"}]
    replay, parents = [], []
    result = await asyncio.wait_for(
        exchange(
            SimpleNamespace(responses=SimpleNamespace(connect=connect)),
            body,
            callback,
            "key",
            replay=replay,
            record_parent=parents.append,
        ),
        2,
    )
    assert result["id"] == ("r1" if compact else "r2")
    assert not steer_active("key", "late")
    assert replay == ([] if compact else [{"role": "user", "content": "change"}])
    assert len(parents) == (0 if compact else 1)


def test_background_checkpoint(monkeypatch):
    from unittest.mock import Mock

    from penguin.engine import Engine
    from penguin.llm.tool_journal import ToolJournal
    from penguin.system.state import Session
    from penguin.tools.runtime import ToolCall, ToolResult

    session = Session()
    manager = SimpleNamespace(save_session=Mock(return_value=True))
    cm = SimpleNamespace(
        conversation=SimpleNamespace(session=session, session_manager=manager)
    )
    engine = Engine.__new__(Engine)
    ToolJournal(cm.conversation, session).checkpoint("resp_x")
    call = ToolCall("c", "test", {}, "responses")
    engine._persist_tool_call_record(cm, call)
    engine._persist_tool_result_record(
        cm, call, ToolResult("c", "test", "completed", "ok")
    )
    assert manager.save_session.call_count == 3
    assert session.metadata["openai_background_id"] == "resp_x"
    with pytest.raises(RuntimeError, match="repeat"):
        engine._persist_tool_call_record(cm, call)
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "background")
    state = Continuation()
    body = dict(input=MESSAGES, model=MODEL)
    configure_native(body)
    state.prepare(body, MESSAGES, "a").commit(dict(id="resp_x", output=OUTPUT))
    state.prepare(body, [*MESSAGES, RESULT], "a")
    assert body["previous_response_id"] == "resp_x"
    assert body["input"] == [
        dict(type="function_call_output", call_id="c", output="ok")
    ]


@pytest.mark.asyncio
async def test_retry_background_poll(monkeypatch):
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "background")
    monkeypatch.setattr("penguin.llm.openai_background._POLL_INTERVAL_SECONDS", 0)
    adapter = OpenAIAdapter(
        ModelConfig(
            model=MODEL, provider="openai", api_key="fake", client_preference="native"
        )
    )
    monkeypatch.setattr(
        adapter, "_resolve_oauth_record_for_request", AsyncMock(return_value=None)
    )
    create = AsyncMock(return_value=dict(id="r", status="queued"))
    retrieve = AsyncMock(
        side_effect=[
            ConnectionError("offline"),
            dict(id="r", status="completed", output=OUTPUT),
        ]
    )
    monkeypatch.setattr(adapter.client.responses, "create", create)
    monkeypatch.setattr(adapter.client.responses, "retrieve", retrieve)
    route = CodexRouting("session")
    token = CURRENT_CODEX_ROUTING.set(route)
    try:
        with pytest.raises(ConnectionError):
            await adapter.create_completion(MESSAGES)
        with pytest.raises(ValueError, match="differs"):
            await adapter.create_completion([dict(role="user", content="changed")])
        await adapter.create_completion(MESSAGES)
        assert create.await_count == 1 and retrieve.await_count == 2
        assert route.pending_background is None
    finally:
        CURRENT_CODEX_ROUTING.reset(token)
