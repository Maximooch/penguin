"""Action persistence, work isolation and stale-worker fences."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from typing import TYPE_CHECKING

import pytest

from penguin.project import ProjectManager
from penguin.project.exceptions import StateTransitionError, StorageError
from penguin.runtime.actions import ActionBlocked, ActionJournal
from penguin.runtime.attempts import bind_attempt
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.runtime import ToolCall

if TYPE_CHECKING:
    from pathlib import Path

SEND = ToolCall(
    "private-call",
    "send",
    {"to": "private-destination", "text": "private-body"},
    "responses",
    effect="external_mutation",
)


def _claim(path: Path) -> tuple[ProjectManager, str, ActionJournal]:
    manager = ProjectManager(path)
    task = manager.create_task("Send", "Deliver the update")
    assert manager.claim_task(task.id, owner="executor")
    [run] = manager.runs.list()
    journal = ActionJournal(manager.storage, run.run_id)
    journal.acquire()
    return manager, task.id, journal


@pytest.mark.parametrize(
    ("stage", "expected", "held"),
    [
        ("prepared", "not_dispatched", False),
        ("dispatching", "unknown", True),
        ("acknowledged", "acknowledged", True),
        ("denied", "rejected", False),
        ("read", "interrupted", False),
    ],
)
def test_interruption_barrier_survives_reopen(
    tmp_path: Path, stage: str, expected: str, held: bool
) -> None:
    manager, task_id, journal = _claim(tmp_path)
    call = replace(SEND, name="read_file", effect="read") if stage == "read" else SEND
    op = journal.prepare(call)
    if stage != "prepared":
        journal.dispatch(op)
    if stage == "acknowledged":
        journal.finish(op, status="completed", result_digest="a" * 64)
    elif stage == "denied":
        journal.finish(op, status="error", rejected=True)
    assert manager.release_task_claim(task_id, "executor")
    manager = ProjectManager(tmp_path)
    [record] = manager.runs.actions(journal.run_id)
    assert record.state == expected and record.review_required is held
    assert record.operation_id == op
    assert "private-" not in json.dumps(asdict(record))
    assert record.finished_at and bool(record.dispatched_at) == (stage != "prepared")
    with pytest.raises(ActionBlocked, match="lost_action_owner"):
        journal.finish(op, status="completed")
    if held:
        assert not manager.claim_task(task_id, owner="replacement")
        with pytest.raises(StateTransitionError, match="reconciliation"):
            manager.mark_task_execution_ready_for_review(task_id)
        resolver = manager.runs.resolve_action
        with pytest.raises(ValueError):
            resolver("other-run", op, "applied", proof="receipt")
        with pytest.raises(ValueError):
            resolver(journal.run_id, op, "applied", proof="   ")
        with bind_attempt("worker"), pytest.raises(PermissionError):
            resolver(journal.run_id, op, "not_applied", proof="model says so")
        with (
            execution_context_scope(ExecutionContext(directory=str(tmp_path))),
            pytest.raises(PermissionError),
        ):
            manager.runs.reconcile_files(journal.run_id, op, root=tmp_path)
        decision = resolver(journal.run_id, op, "applied", proof="private-proof")
        assert not decision.review_required and decision.state == expected
        assert (
            resolver(journal.run_id, op, "applied", proof="private-proof") == decision
        )
        with pytest.raises(ValueError):
            resolver(journal.run_id, op, "not_applied", proof="changed")
        events = [asdict(event) for event in manager.runs.events(journal.run_id)]
        assert "private-" not in json.dumps(events)
    assert manager.claim_task(task_id, owner="replacement")
    current, previous = manager.runs.list(task_id=task_id)
    assert current.attempt_number == 2 and previous.status == "cancelled"
    replacement = ActionJournal(manager.storage, current.run_id)
    replacement.acquire()
    if held:
        with pytest.raises(ActionBlocked, match="already_applied"):
            replacement.prepare(replace(SEND, id="new-provider-call"))
    else:
        assert replacement.prepare(SEND) != op


def test_reopened_schedulers_skip_held_tasks_until_resolution(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Delivery", "Send and audit")
    task = manager.create_task("Send", "Deliver update", project.id, priority=1)
    assert manager.claim_task(task.id, owner="executor")
    [run] = manager.runs.list()
    journal = ActionJournal(manager.storage, run.run_id)
    journal.acquire()
    op = journal.prepare(SEND)
    journal.dispatch(op)
    journal.finish(op, status="completed", result_digest="a" * 64)
    assert manager.release_task_claim(task.id, "executor")

    manager = ProjectManager(tmp_path)
    assert [item.id for item in manager.get_active_tasks()] == [task.id]
    assert manager.get_next_task() is None
    assert manager.get_next_task_dag(project.id) is None
    other = manager.create_task("Audit", "Inspect logs", project.id, priority=2)
    assert manager.get_next_task(project.id).id == other.id
    assert [item.id for item in manager.get_ready_tasks(project.id)] == [other.id]
    assert not manager.claim_task(task.id, owner="replacement")

    manager.runs.resolve_action(run.run_id, op, "applied", proof="delivery receipt")
    assert manager.get_next_task(project.id).id == task.id
    assert {item.id for item in manager.get_ready_tasks(project.id)} == {
        task.id,
        other.id,
    }


def test_atomic_receipt_and_single_owner_even_under_contention(tmp_path: Path) -> None:
    manager, _, journal = _claim(tmp_path)
    with pytest.raises(ActionBlocked):
        ActionJournal(manager.storage, journal.run_id).acquire()
    op = journal.prepare(SEND)

    def dispatch(_: int) -> bool:
        try:
            journal.dispatch(op)
        except ActionBlocked:
            return False
        return True

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(dispatch, range(10))) == 1
    with manager.storage._get_connection() as db:
        db.execute(
            "CREATE TRIGGER deny_ack BEFORE INSERT ON run_events "
            "WHEN NEW.type='action.acknowledged' "
            "BEGIN SELECT RAISE(ABORT, 'no disk'); END"
        )
    with pytest.raises(StorageError, match="no disk"):
        journal.finish(op, status="completed")
    [action] = manager.runs.actions(journal.run_id)
    assert action.state == "dispatching"
    with pytest.raises(ActionBlocked):
        journal.check_completion()
    with pytest.raises(ActionBlocked):
        manager.upsert_runtime_job(
            replace(manager.get_runtime_job(journal.run_id), status="completed")
        )
    assert manager.runs.get(journal.run_id).status == "running"
    journal.release()
    [unknown] = manager.runs.actions(journal.run_id)
    assert unknown.state == "unknown" and unknown.review_required
    with pytest.raises(ValueError):
        manager.runs.resolve_action(journal.run_id, op, "not_applied", proof="no")
    with pytest.raises(ActionBlocked):
        ActionJournal(manager.storage, journal.run_id).acquire()


def test_identity_matches_full_canonical_arguments_scope_and_owner(
    tmp_path: Path,
) -> None:
    manager, _, journal = _claim(tmp_path)
    op = journal.prepare(SEND)
    journal.dispatch(op)
    journal.finish(op, status="completed", result_digest="a" * 64)
    with pytest.raises(ActionBlocked, match="already_recorded"):
        journal.prepare(
            replace(SEND, arguments=dict(reversed(list(SEND.arguments.items()))))
        )
    with pytest.raises(ActionBlocked, match="identity_conflict"):
        journal.prepare(replace(SEND, arguments={"text": "new"}))
    with execution_context_scope(ExecutionContext(directory="private-other-directory")):
        with pytest.raises(ActionBlocked, match="identity_conflict"):
            journal.prepare(SEND)
    journal.release()
    with pytest.raises(ActionBlocked):
        journal.prepare(replace(SEND, id="different"))
    second = ActionJournal(manager.storage, journal.run_id)
    second.acquire()
    read = replace(SEND, effect="read", name="read_file")
    for _ in range(2):
        read_id = second.prepare(read)
        second.dispatch(read_id)
        second.finish(read_id, status="completed")
    first, a, b = manager.runs.actions(journal.run_id)
    assert first.generation == 1 and a.generation == b.generation == 2
    assert a.operation_id != b.operation_id and a.input_digest == b.input_digest
    assert a.finished_at and b.finished_at
    assert manager.runs.actions(journal.run_id, offset=1, limit=1) == [a]
    second.check_completion()


def test_suspended_worker_cannot_take_credit_for_a_later_generation(
    tmp_path: Path,
) -> None:
    manager, _, first = _claim(tmp_path)
    op = first.prepare(SEND)
    first.dispatch(op)
    first.finish(op, status="completed")
    # Some hosts record a question and the suspension in the same
    # transaction, before the operation callback returns to its monitor.
    run = manager.get_runtime_job(first.run_id)
    manager.upsert_runtime_job(replace(run, status="waiting_input"))
    first.check_completion()
    with pytest.raises(ActionBlocked, match="lost_action_owner"):
        first.prepare(replace(SEND, id="late"))

    manager.upsert_runtime_job(replace(run, status="running"))
    second = ActionJournal(manager.storage, run.job_id)
    second.acquire()
    with pytest.raises(ActionBlocked, match="already_applied"):
        second.prepare(replace(SEND, id="fresh"))
    manager.upsert_runtime_job(replace(run, status="completed"))
    second.check_completion()
    with pytest.raises(ActionBlocked, match="lost_action_owner"):
        first.check_completion()


def test_stop_before_dispatch_and_reject_late_receipts(tmp_path: Path) -> None:
    manager, _, journal = _claim(tmp_path)
    first = journal.prepare(SEND)
    journal.dispatch(first)
    other = journal.prepare(replace(SEND, id="other"))
    assert manager.runs.cancel(journal.run_id).cancel_requested
    with pytest.raises(ActionBlocked):
        journal.dispatch(other)
    with pytest.raises(ActionBlocked):
        journal.finish(first, status="completed")
    manager.upsert_runtime_job(
        replace(manager.get_runtime_job(journal.run_id), status="cancelled")
    )
    assert [a.state for a in manager.runs.actions(journal.run_id)] == [
        "unknown",
        "not_dispatched",
    ]
