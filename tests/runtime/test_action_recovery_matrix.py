"""Mixed in-flight operations across a restart. Each pytest node is one seed.

Set PENGUIN_RECOVERY_CASES=1000 for the extended sweep. The subprocess tests
cover real process exits separately. Here only the owner probe is simulated.
"""

from __future__ import annotations

import os
import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

from penguin.project import ProjectManager
from penguin.runtime import recovery
from penguin.runtime.actions import ActionBlocked, ActionJournal
from penguin.runtime.attempts import begin_attempt
from penguin.tools.runtime import ToolCall

if TYPE_CHECKING:
    from pathlib import Path

_OBSERVATIONS = {
    "intent": "not_dispatched",
    "denied": "rejected",
    "read": "interrupted",
    "before_write": "unknown",
    "lost_receipt": "unknown",
    "after_receipt": "acknowledged",
}


def _deliver(recipient: Path, message: str) -> None:
    """An append-only recipient with no built-in duplicate protection."""
    with recipient.open("a", encoding="utf-8") as log:
        log.write(message + "\n")


@pytest.mark.parametrize("seed", range(int(os.getenv("PENGUIN_RECOVERY_CASES", "10"))))
def test_recover_mixed_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    rng = random.Random(seed)
    workspace = tmp_path / "workspace"
    recipient = tmp_path / "recipient"
    recipient.touch()
    manager = ProjectManager(workspace)
    task = manager.create_task("Batch", "Deliver each message once")
    with manager.storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        run = begin_attempt(db, task, claimed=False, kind="runmode_task")
        db.commit()
    worker = ActionJournal(manager.storage, run.job_id)
    worker.acquire()
    pending = {}
    stages = rng.choices(list(_OBSERVATIONS), k=rng.randint(2, 7))
    for i, stage in enumerate(stages):
        message = f"item-{i}"
        call = ToolCall(
            f"original-{i}",
            "read_file" if stage == "read" else "send",
            {"message": message, "batch": seed},
            "responses",
            effect="read" if stage == "read" else "external_mutation",
        )
        op = worker.prepare(call)
        pending[op] = (stage, call, message)
        if stage == "intent":
            continue
        worker.dispatch(op)
        if stage == "denied":
            worker.finish(op, status="error", rejected=True)
            continue
        worker.authorize(op, call.name, dict(call.arguments), [message])
        if stage in {"lost_receipt", "after_receipt"}:
            _deliver(recipient, message)
        if stage == "after_receipt":
            worker.finish(op, status="completed")

    cancelled = rng.choice([False, True])
    if cancelled:
        manager.runs.cancel(run.job_id)
    manager = ProjectManager(workspace)
    if any(stage not in {"denied", "read"} for stage in stages):
        assert not manager.claim_task(task.id, owner="too-early")
    monkeypatch.setattr(recovery, "owner_has_exited", lambda owner: True)
    now = datetime.now(timezone.utc) + timedelta(hours=1)
    assert recovery.recovery_sweep(manager.storage, now=now).settled == 1
    assert recovery.recovery_sweep(manager.storage, now=now).settled == 0
    outcome = manager.runs.completion(run.job_id)
    assert outcome and outcome.execution == ("cancelled" if cancelled else "stale")
    assert outcome.acceptance.status == "unverified"

    # The independent recipient is the only source of the operator's decisions.
    delivered = recipient.read_text(encoding="utf-8").splitlines()
    assert delivered == [
        message
        for stage, _, message in pending.values()
        if stage in {"lost_receipt", "after_receipt"}
    ]
    actions = manager.runs.actions(run.job_id)
    assert {action.operation_id for action in actions} == set(pending)
    rng.shuffle(actions)
    for action in actions:
        op = action.operation_id
        stage, _, message = pending[op]
        with pytest.raises(ActionBlocked, match="lost_action_owner"):
            worker.finish(op, status="completed")
        assert action.state == _OBSERVATIONS[stage]
        held = stage in {"before_write", "lost_receipt", "after_receipt"}
        assert action.review_required == held
        if held:
            assert manager.get_next_task() is None
            assert not manager.claim_task(task.id, owner="partial-review")
            manager.runs.resolve_action(
                run.job_id,
                op,
                "applied" if message in delivered else "not_applied",
                proof=f"recipient-log-{message}",
            )
    assert recipient.read_text(encoding="utf-8").splitlines() == delivered

    manager = ProjectManager(workspace)
    assert manager.claim_task(task.id, owner="replacement")
    [latest] = manager.runs.list(task_id=task.id, limit=1)
    replacement = ActionJournal(manager.storage, latest.run_id)
    replacement.acquire()
    authorized = {
        message
        for stage, _, message in pending.values()
        if stage != "read" and rng.choice([False, True, True])
    }
    for action in reversed(actions):
        stage, call, message = pending[action.operation_id]
        if stage == "read":
            continue
        retry = replace(
            call, id=f"new-{message}", arguments={"batch": seed, "message": message}
        )
        if message in delivered:
            with pytest.raises(ActionBlocked, match="already_applied"):
                replacement.prepare(retry)
            continue
        op = replacement.prepare(retry)
        replacement.dispatch(op)
        if message not in authorized:
            replacement.finish(op, status="error", rejected=True)
            continue
        replacement.authorize(op, retry.name, dict(retry.arguments), [message])
        _deliver(recipient, message)
        replacement.finish(op, status="completed")
    replacement.check_completion()
    replacement.release()
    assert sorted(recipient.read_text(encoding="utf-8").splitlines()) == sorted(
        set(delivered) | authorized
    )
