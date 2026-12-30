"""Do not turn historical operator exchanges into public status fields."""

from __future__ import annotations

import json

import pytest

from penguin.runtime.clarification_view import (
    audience_tag,
    public_question,
    public_task_metadata,
    turn_metadata,
)
from penguin.security.approval_owner import approval_owner_scope
from penguin.web.services.opencode_events import record_opencode_event, sse_event_frame


def test_audience_is_private_per_question_and_never_reused_as_metadata() -> None:
    with approval_owner_scope("first"):
        tag = audience_tag("q")
        assert tag != audience_tag("next")
        question = {
            "question_id": "q",
            "status": "answered",
            "question": "private-question",
            "answer": "private-answer",
            "notes": "private-comment",
            "waiting_seconds": 42,
            "_audience": tag,
        }
        stored = {"clarification_requests": [question]}
        own = json.dumps(public_task_metadata(stored))
        assert "private-question" in own and tag not in own
        assert "private-answer" not in own and "private-comment" not in own
        assert "private-" not in json.dumps(turn_metadata(stored))
        assert "question" not in public_question({**question, "question_id": "next"})
        assert stored["clarification_requests"][0]["answer"] == "private-answer"
    for owner in ("second", None):
        with approval_owner_scope(owner):
            summary = public_question(question)
            assert summary == {
                "question_id": "q",
                "status": "answered",
                "waiting_seconds": 42,
            }
            assert "question" not in public_question({**question, "_audience": None})


@pytest.mark.parametrize("kind", ["clarification_needed", "clarification_answered"])
def test_legacy_status_replay_and_direct_publishers_omit_clarification_body(
    kind: str,
) -> None:
    raw = {
        "type": "session.status",
        "properties": {
            "sessionID": "current",
            "status": {"type": kind, "prompt": "private-question"},
            "info": {
                "task_id": "task-id",
                "answer": "private-answer",
                "prompt": "private-question",
                "clarification": {
                    "question_id": "question-id",
                    "notes": "private-notes",
                },
            },
        },
    }
    # A pre-upgrade replay can bypass the current producer entirely.
    frame = sse_event_frame(raw)
    assert "private-" not in frame and "question-id" in frame
    assert "private-question" in json.dumps(raw)
    envelope = record_opencode_event(object(), raw, persist=False)
    assert "private-" not in json.dumps([envelope, raw])
    assert envelope["payload"]["info"] == {
        "task_id": "task-id",
        "question_id": "question-id",
    }
