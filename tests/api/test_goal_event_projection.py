"""Only bounded goal accounting may enter a public replay record."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from penguin.system.runtime_event_ledger import RuntimeEventLedger
from penguin.system.runtime_events import build_runtime_event

if TYPE_CHECKING:
    from pathlib import Path


def test_goal_outcome_replay_keeps_accounting_and_excludes_private_history(
    tmp_path: Path,
) -> None:
    ledger = RuntimeEventLedger(tmp_path / "events.db")
    accounting = {
        "sessionID": "timed",
        "runID": "goalrun_abcdef",
        "status": "time_budget_reached",
        "attempt": 2,
        "total_tokens": 77,
        "iterations": 3,
        "action_count": 1,
        "elapsed_ms": 5400,
        "time_budget_seconds": 18000,
    }
    private = {
        "objective": "Confidential project objective",
        "last_result": {
            "message": "Confidential progress",
            "evidence": {"file": "sensitive/example.py"},
        },
    }
    assert ledger.append(
        build_runtime_event(
            event_type="session.goal.updated",
            payload={**accounting, "goal": private},
        )
    )
    [event] = ledger.newest(limit=5)
    assert event["payload"] == accounting
    assert event["privacy"]["requires_resync"] is True
    encoded = json.dumps(event)
    assert "Confidential" not in encoded
    assert "sensitive/example.py" not in encoded


def test_provider_failure_replay_preserves_safe_categories_only(tmp_path: Path) -> None:
    ledger = RuntimeEventLedger(tmp_path / "providers.db")
    for category in ("reservation", "empty_response"):
        assert ledger.append(
            build_runtime_event(
                event_type="session.error",
                payload={
                    "sessionID": "timed",
                    "category": category,
                    "message": "Private content",
                },
            )
        )
    events = ledger.newest(limit=5)
    assert {event["payload"]["category"] for event in events} == {
        "reservation",
        "empty_response",
    }
    assert "Private content" not in json.dumps(events)
