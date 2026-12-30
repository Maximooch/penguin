"""A local UI message key alone is not a usable continuation."""

from __future__ import annotations

import pytest

from penguin.llm.provider_events import is_identifier_only_reply, public_provider_error

from .fake_openrouter import RouterWire, stream
from .sse import chunk, events, tool_fragment
from .test_engine_recovery import _events, _run, _runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [True, False])
async def test_unrequested_local_id_aborts_the_stream_once(
    wire: RouterWire, single: bool
) -> None:
    engine, session, core, execute = _runtime(wire)
    token = f"msg_{session.id}_1788665009990_00"
    wire.responses.append(
        stream(
            events(chunk(content=token[:12]), chunk(content=token[12:], finish="stop"))
        )
    )
    result = await _run(engine, wire, single=single)
    assert result["status"] == "llm_empty_response_error"
    assert result["assistant_response"] == ""
    assert result["error"]["category"] == "identifier_only"
    assert "last tool result" in result["error"]["message"]
    assert public_provider_error(result) == result["error"]
    assert token not in repr((result, _events(core), session.messages))
    assert [event["type"] for event in _events(core)] == ["provider.error"]
    core.abort_streaming_message.assert_called_once()
    core.finalize_streaming_message.assert_not_called()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_spurious_preamble_does_not_erase_a_valid_tool(
    wire: RouterWire,
) -> None:
    engine, session, core, execute = _runtime(wire)
    token = f"msg_{session.id}_1788665009990_100"
    wire.responses.extend(
        [
            stream(
                events(
                    chunk(content=token),
                    tool_fragment(0, '{"path":"a.py"}', call_id="r1", name="read_file"),
                    chunk(finish="tool_calls"),
                )
            ),
            stream(events(chunk(content="Read a.py.", finish="stop"))),
        ]
    )
    result = await _run(engine, wire, single=False)
    assert result["assistant_response"] == "Read a.py."
    assert token not in repr(session.messages)
    assert len(result["action_results"]) == 1
    execute.assert_called_once()
    core.abort_streaming_message.assert_called_once()


def test_guard_only_matches_unrequested_whole_local_identifiers() -> None:
    key = "msg_session_X_1788665009990_00"
    sid = "session-X"
    assert is_identifier_only_reply(key, sid, [])
    assert not is_identifier_only_reply(key, "session-Y", [])
    assert not is_identifier_only_reply("See " + key, sid, [])
    assert not is_identifier_only_reply(key + ".", sid, [])
    assert not is_identifier_only_reply(key[:-1], sid, [])
    for content in [f"repeat {key}", [{"type": "text", "text": key}]]:
        messages = [{"role": "user", "content": content}]
        assert not is_identifier_only_reply(key, sid, messages)
        messages.append({"role": "user", "content": "continue"})
        assert is_identifier_only_reply(key, sid, messages)
