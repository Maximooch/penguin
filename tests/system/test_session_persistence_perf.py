"""Tests for fast session persistence, coalesced background saves, and transcript bounds."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

from penguin.core_runtime import opencode_transcript, stream_events
from penguin.system.session_manager import SessionManager
from penguin.system.state import Message, MessageCategory, Session


def test_session_to_json_is_compact_and_round_trips() -> None:
    session = Session(id="s-compact", metadata={"k": "v"})
    session.add_message(
        Message(role="user", content="hello", category=MessageCategory.DIALOG)
    )
    raw = session.to_json()
    assert "\n" not in raw
    parsed = Session.from_json(raw)
    assert parsed.id == "s-compact"
    assert parsed.messages[0].content == "hello"


def test_request_save_coalesces_bursts_and_flushes_durably(
    tmp_path: Path, monkeypatch
) -> None:
    sm = SessionManager(base_path=str(tmp_path), auto_save_interval=0)
    session = sm.create_session()
    save_calls: list[str] = []
    real_save = sm.save_session

    def _counting_save(s: Session | None = None) -> bool:
        save_calls.append((s or session).id)
        return real_save(s)

    monkeypatch.setattr(sm, "save_session", _counting_save)

    for idx in range(10):
        session.add_message(
            Message(role="user", content=f"msg-{idx}", category=MessageCategory.DIALOG)
        )
        assert sm.request_save(session, debounce_seconds=5.0) is True

    # Nothing blocked synchronously during the burst
    assert save_calls == []

    # Flushing coalesces all 10 rapid updates into exactly 1 atomic disk write
    flushed = sm.flush_pending_saves()
    assert flushed == 1
    assert len(save_calls) == 1

    on_disk = json.loads((tmp_path / f"{session.id}.json").read_text(encoding="utf-8"))
    assert len(on_disk["messages"]) == 10


def test_save_index_fast_path_preserves_peer_updates(tmp_path: Path) -> None:
    m1 = SessionManager(base_path=str(tmp_path), auto_save_interval=0)
    m2 = SessionManager(base_path=str(tmp_path), auto_save_interval=0)

    s1 = Session(id="peer-1", metadata={"title": "first"})
    assert m1.save_session(s1)
    assert m1._last_index_stat is not None

    # Repeat save on m1 uses fast path (inode unchanged)
    s1.metadata["title"] = "first-v2"
    assert m1.save_session(s1)

    # Peer m2 writes a new session -> inode changes -> m1 merges without erasing peer-2
    s2 = Session(id="peer-2", metadata={"title": "second"})
    assert m2.save_session(s2)

    s1.metadata["title"] = "first-v3"
    assert m1.save_session(s1)

    idx = json.loads((tmp_path / "session_index.json").read_text(encoding="utf-8"))
    assert set(idx.keys()) == {"peer-1", "peer-2"}
    assert idx["peer-1"]["title"] == "first-v3"
    assert idx["peer-2"]["title"] == "second"


def test_opencode_transcript_bounds_oversized_tool_outputs() -> None:
    metadata: dict = {}
    big_output = "A" * 20_000
    res = opencode_transcript.apply_transcript_event(
        metadata=metadata,
        event_type="message.part.updated",
        properties={
            "part": {
                "id": "p1",
                "sessionID": "s1",
                "messageID": "m1",
                "type": "tool",
                "state": {
                    "status": "completed",
                    "output": big_output,
                    "metadata": {"output": big_output},
                },
            }
        },
        session_id="s1",
        assistant_info_factory=lambda mid, sid: {"id": mid, "sessionID": sid},
    )
    assert res.should_save is True
    stored = metadata[opencode_transcript.TRANSCRIPT_KEY]["messages"]["m1"]["parts"]["p1"]
    assert len(stored["state"]["output"]) < 4_200
    assert "omitted in transcript" in stored["state"]["output"]
    assert len(stored["state"]["metadata"]["output"]) < 4_200


def test_wallet_guard_does_not_warn_on_valid_tool_only_turn(caplog) -> None:
    class _SM:
        def finalize(self, **_kw):
            msg = SimpleNamespace(
                id="m_tool",
                role="assistant",
                content="",
                was_empty=True,
                metadata={"tool_calls": [{"id": "c1", "name": "edit_file"}]},
                timestamp="2026-12-22T23:00:00",
                tokens=0,
                agent_id="default",
                recipient_id=None,
                message_type="message",
                to_dict=lambda: {"content": ""},
            )
            return msg, []

        def get_active_agents(self):
            return []

    owner = SimpleNamespace(
        conversation_manager=None,
        _stream_manager=_SM(),
        _runmode_stream_callback=None,
    )
    owner._resolve_stream_scope_id = lambda _c, aid: aid
    owner._filter_internal_markers_from_event = lambda d: d

    test_logger = logging.getLogger("test.wallet_guard_quiet")
    with caplog.at_level(logging.WARNING, logger="test.wallet_guard_quiet"):
        stream_events.finalize_streaming_message(
            owner, agent_id="default", logger=test_logger
        )
    assert not any("WALLET_GUARD" in rec.message for rec in caplog.records)


def test_wallet_guard_quiet_when_has_pending_tool_calls_passed(caplog) -> None:
    """Suppress WALLET_GUARD warning when engine knows provider has pending tool calls."""
    from penguin.core_runtime import stream_events

    class _EmptyToolOnlySM:
        def finalize(self, **_kw):
            msg = SimpleNamespace(
                id="m_tool_only",
                role="assistant",
                content="[Empty response from model]",
                was_empty=True,
                metadata={},  # StreamManager doesn't carry native tool_calls yet
                timestamp="2026-12-23T01:05:00",
                tokens=0,
                agent_id="default",
                recipient_id=None,
                message_type="message",
                to_dict=lambda: {"content": "[Empty response from model]"},
            )
            return msg, []

        def get_active_agents(self):
            return []

    owner = SimpleNamespace(
        conversation_manager=None,
        _stream_manager=_EmptyToolOnlySM(),
        _runmode_stream_callback=None,
    )
    owner._resolve_stream_scope_id = lambda _c, aid: aid
    owner._filter_internal_markers_from_event = lambda d: d

    test_logger = logging.getLogger("test.wallet_guard_pending_tools")
    with caplog.at_level(logging.WARNING, logger="test.wallet_guard_pending_tools"):
        stream_events.finalize_streaming_message(
            owner,
            agent_id="default",
            has_pending_tool_calls=True,
            logger=test_logger,
        )
    assert not any("WALLET_GUARD" in rec.message for rec in caplog.records)
