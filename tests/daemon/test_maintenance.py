"""One-shot housekeeping is scoped to the configured workspace."""

from __future__ import annotations

import json

import pytest

from penguin.cli.entrypoint import main
from penguin.daemon.maintenance import maintain
from penguin.daemon.state import GatewayBusy, Layout, exclusive
from penguin.system.runtime_event_ledger import RuntimeEventLedger
from penguin.system.session_manager import SessionManager
from penguin.system.state import Session


def test_maintenance_reconciles_indexes_and_counts_without_rewriting_transcripts(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = layout.workspace / "conversations"
    root.mkdir(parents=True)
    transcript = root / "s.json"
    original = Session(
        id="s", metadata={"_penguin_goal_v1": {"status": "active"}}
    ).to_json()
    transcript.write_text(original, encoding="utf-8")
    agent = SessionManager(str(root / "agent"), auto_save_interval=0)
    assert agent.save_session(Session(id="child"))
    agent.close()
    ledger = layout.workspace / "runtime_events" / "runtime_events.db"
    ledger.parent.mkdir()
    ledger.touch()
    cleanups = []
    monkeypatch.setattr(
        RuntimeEventLedger, "cleanup", lambda self: cleanups.append(self.path)
    )
    preview = maintain(layout, dry_run=True)
    assert preview["stores"] == 2
    assert not layout.directory.exists() and not cleanups
    assert not (root / "session_index.json").exists()
    result = maintain(layout)
    assert result["sessions"] == 2 and result["active_goals"] == 1
    assert maintain(layout) == result
    assert (
        json.loads((root / "session_index.json").read_bytes())["s"]["message_count"]
        == 0
    )
    assert transcript.read_text(encoding="utf-8") == original
    assert cleanups == [ledger, ledger]


def test_no_work_dry_run_does_not_create_a_workspace(
    layout: Layout, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["maintenance", "run", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stores"] == 0
    assert not layout.workspace.exists()
    assert not layout.directory.exists()


def test_maintenance_never_opens_external_ledger(
    layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "PENGUIN_RUNTIME_EVENT_LEDGER_PATH", str(layout.directory / "external.db")
    )
    assert not maintain(layout)["ledger_cleanup"]
    assert not (layout.directory / "external.db").exists()


def test_overlapping_maintenance_is_rejected(layout: Layout) -> None:
    layout.prepare()
    with exclusive(layout.directory / "maintenance.lock"), pytest.raises(GatewayBusy):
        maintain(layout)


def test_maintenance_rejects_indirect_files(layout: Layout) -> None:
    directory = layout.workspace / "runtime_events"
    directory.mkdir(parents=True)
    target = layout.workspace / "elsewhere"
    target.write_bytes(b"keep")
    (directory / "runtime_events.db").hardlink_to(target)
    with pytest.raises(ValueError, match="Unsafe event ledger"):
        maintain(layout)
    assert target.read_bytes() == b"keep"
