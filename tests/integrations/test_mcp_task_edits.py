"""Test MCP project updates against real SQLite state and the scheduler."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.integrations.mcp.server import build_penguin_mcp_server
from penguin.project.exceptions import DependencyError
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.project.runtime_jobs import build_runtime_job_record

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def pm(tmp_path: Path) -> SimpleNamespace:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Example", "Guarded task updates")
    server = build_penguin_mcp_server(
        SimpleNamespace(get_tools=lambda: []),
        core=SimpleNamespace(project_manager=manager),
    )

    def call(tool: str, **args: Any) -> dict[str, Any]:
        return json.loads(server.call_tool("penguin_pm_" + tool, args))

    def create(name: str, **options: Any) -> Any:
        return manager.create_task(name, name, project_id=project.id, **options)

    def edit(task: Any, changes: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return call(
            "update_task",
            task_id=task.id,
            changes=changes,
            expected_updated_at=task.updated_at,
            dry_run=False,
            **extra,
        )

    return SimpleNamespace(
        manager=manager,
        server=server,
        call=call,
        create=create,
        edit=edit,
        project_id=project.id,
    )


def test_reviewed_version_and_metadata_cannot_overwrite_control_fields(
    pm: SimpleNamespace,
) -> None:
    task = pm.create("First", custom="retained")
    proposed = {
        "metadata": {
            "note": "requested",
            "clarification_requests": [{"status": "open"}],
        }
    }
    preview = pm.call("update_task", task_id=task.id, changes=proposed)
    assert preview["status"] == "dry_run"
    assert preview["expected_updated_at"] == task.updated_at
    assert pm.manager.get_task(task.id).metadata == {"custom": "retained"}
    missing = pm.call("update_task", task_id=task.id, changes=proposed, dry_run=False)
    assert missing["error"] == "task_update_rejected"
    assert pm.edit(task, proposed, project_id="other")["error"] == "task_not_found"
    assert pm.edit(task, proposed)["status"] == "applied"
    assert (
        pm.edit(task, {"metadata": {"note": "stale"}})["error"]
        == "task_update_rejected"
    )
    saved = pm.manager.get_task(task.id)
    assert saved.metadata == {"custom": "retained", "annotations": proposed["metadata"]}
    assert pm.manager.can_schedule(saved)
    assert saved.updated_at != task.updated_at


def test_dependency_filters_see_upstream_tasks_outside_the_requested_subset(
    pm: SimpleNamespace,
) -> None:
    upstream = pm.create("Prerequisite")
    dependent = pm.create("Dependent", parent_task_id=upstream.id)
    changes = {
        "dependency_specs": [{"task_id": upstream.id, "policy": "review_ready_ok"}]
    }
    assert pm.edit(dependent, changes)["status"] == "applied"

    def list_ids(**filters: str) -> list[str]:
        result = pm.call("list_tasks", project_id=pm.project_id, **filters)
        return [task["id"] for task in result["tasks"]]

    assert list_ids(readiness="ready") == [upstream.id]
    assert list_ids(readiness="blocked") == [dependent.id]
    assert pm.manager.claim_task(upstream.id, owner="worker")
    assert list_ids(phase="implement", readiness="not_ready") == [upstream.id]
    pm.manager.mark_task_execution_ready_for_review(upstream.id, claim_id="worker")
    assert list_ids(phase="pending", parent_task_id=upstream.id, readiness="ready") == [
        dependent.id
    ]
    assert pm.call("list_tasks", phase="unknown")["error"] == "invalid_phase"
    assert pm.call("list_tasks", readiness="any")["error"] == "invalid_readiness"


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "completed"},
        {"status": "running"},
        {"status": "pending_review"},
        {"phase": "done"},
        {"phase": "implement"},
        {"phase": "blocked", "metadata": {"attempt": 5}},
        {"claim_id": "forged"},
        {"dependency_specs": [{"task_id": "x", "policy": "artifact_ready"}]},
    ],
)
def test_edits_cannot_approve_claim_or_bypass_the_lifecycle(
    pm: SimpleNamespace, changes: dict[str, Any]
) -> None:
    task = pm.create("Guarded")
    assert pm.edit(task, changes)["error"] == "invalid_task_update"
    assert pm.manager.get_task(task.id) == task


def test_owner_review_and_one_shot_reservations_exclude_edits(
    pm: SimpleNamespace,
) -> None:
    task = pm.create("Owned")
    claimed = pm.manager.claim_task(task.id, owner="worker")
    assert pm.edit(claimed, {"status": "cancelled"})["error"] == "task_update_rejected"
    assert pm.manager.owns_task(pm.manager.get_task(task.id), "worker")
    submitted = pm.manager.mark_task_execution_ready_for_review(
        task.id, claim_id="worker"
    )
    assert pm.edit(submitted, {"recipe": None})["error"] == "task_update_rejected"
    assert pm.manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW
    reserved = pm.create("Reserved")
    pm.manager.upsert_runtime_job(
        build_runtime_job_record(
            job_id="one-shot",
            kind="runmode_task",
            task_id=reserved.id,
            status="running",
        )
    )
    assert pm.edit(reserved, {"metadata": {"x": 1}})["error"] == "task_update_rejected"
    assert not pm.call("list_tasks", readiness="ready")["tasks"]


def test_graph_cycle_and_cross_project_edits_are_atomic(
    pm: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = pm.create("First"), pm.create("Second")
    foreign = pm.manager.create_task("Foreign", "Independent task")
    for ref in (first, foreign):
        changes = {"metadata": {"note": 1}, "dependency_specs": [{"task_id": ref.id}]}
        assert pm.edit(first, changes)["error"] == "task_update_rejected"
        assert pm.manager.get_task(first.id).metadata == {}
    barrier = Barrier(2)
    write = pm.manager.storage.write_task_definition

    def racing_write(*args: Any, **kwargs: Any) -> None:
        barrier.wait(timeout=5)
        write(*args, **kwargs)

    monkeypatch.setattr(pm.manager.storage, "write_task_definition", racing_write)

    def link(source: Any, target: Any) -> str:
        try:
            pm.manager.edit_task(
                source.id,
                {"dependency_specs": [{"task_id": target.id}]},
                expected_updated_at=source.updated_at,
                dry_run=False,
            )
        except DependencyError:
            return "cycle"
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(link, first, second)
        right = pool.submit(link, second, first)
        assert {left.result(), right.result()} == {"cycle", "saved"}
    assert len(pm.manager.get_ready_tasks(pm.project_id)) == 1


def test_authoring_cannot_stomp_a_claim_acquired_after_validation(
    pm: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = pm.create("Race")
    write = pm.manager.storage.write_task_definition

    def claim_and_write(*args: Any, **kwargs: Any) -> None:
        assert pm.manager.claim_task(task.id, owner="worker")
        write(*args, **kwargs)

    monkeypatch.setattr(pm.manager.storage, "write_task_definition", claim_and_write)
    rejected = pm.edit(task, {"metadata": {"note": "stale"}})
    assert rejected["error"] == "task_update_rejected"
    saved = pm.manager.get_task(task.id)
    assert saved.metadata == {}
    assert pm.manager.owns_task(saved, "worker")


def test_new_tasks_have_complete_fields_before_publication(
    pm: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create = pm.manager.create_task

    def claim_after_create(**kwargs: Any) -> Any:
        task = create(**kwargs)
        assert pm.manager.get_task(task.id).definition_of_done == "Checked"
        assert pm.manager.claim_task(task.id, owner="worker")
        return task

    monkeypatch.setattr(pm.manager, "create_task", claim_after_create)
    result = pm.call(
        "create_task",
        title="Creation",
        project_id=pm.project_id,
        blueprint_id="EX-1",
        definition_of_done="Checked",
    )
    saved = pm.manager.get_task(result["task"]["id"])
    assert pm.manager.owns_task(saved, "worker")
    assert saved.blueprint_id == "EX-1"


def test_status_and_phase_use_validated_transitions_and_preserve_history(
    pm: SimpleNamespace,
) -> None:
    task = pm.create("Lifecycle")
    for changes in (
        {"phase": "blocked"},
        {"phase": "pending"},
        {"status": "cancelled"},
        {"status": "active"},
    ):
        assert pm.edit(task, changes)["status"] == "applied"
        task = pm.manager.get_task(task.id)
    history = task.transition_history
    assert len(history) == 2
    assert pm.edit(task, {"metadata": {"tag": "later"}})["status"] == "applied"
    assert pm.manager.get_task(task.id).transition_history == history


def test_recipe_and_artifact_updates_use_existing_validation(
    pm: SimpleNamespace,
    tmp_path: Path,
) -> None:
    (tmp_path / "plan.md").write_text(
        "# Plan\n\n## Tasks\n- [ ] <P-1> Demo\n\n## Usage Recipes\n"
        "- recipe: smoke\n  description: Test\n  - shell: echo test\n",
        encoding="utf-8",
    )
    task = pm.create("Recipe", blueprint_source="plan.md")
    assert pm.edit(task, {"recipe": "missing"})["error"] == "task_update_rejected"
    assert pm.edit(task, {"recipe": "smoke"})["status"] == "applied"
    task = pm.manager.get_task(task.id)
    assert pm.manager.resolve_task_recipe(task.id)["name"] == "smoke"
    evidence = {"key": "report", "kind": "file", "valid": True, "path": "../outside"}
    assert (
        pm.edit(task, {"artifact_evidence": evidence})["error"]
        == "task_update_rejected"
    )
    (tmp_path / "report.txt").write_text("checked", encoding="utf-8")
    evidence["path"] = "report.txt"
    applied = pm.edit(task, {"artifact_evidence": evidence})
    assert applied["status"] == "applied"
    item = applied["task"]["artifact_evidence"][0]
    assert item["producer_task_id"] == task.id and item["valid"]
    assert "_verification" in item["metadata"]


@pytest.mark.asyncio
async def test_real_sdk_preview_and_typed_application(pm: SimpleNamespace) -> None:
    memory = pytest.importorskip("mcp.shared.memory")
    task = pm.create("SDK")
    async with memory.create_connected_server_and_client_session(
        pm.server.create_fastmcp()
    ) as client:
        tool = "penguin_pm_update_task"
        arguments = {"task_id": task.id, "changes": {"metadata": {"note": "ok"}}}
        preview = await client.call_tool(tool, arguments)
        assert not preview.isError, preview
        payload = json.loads(preview.content[0].text)
        assert payload["status"] == "dry_run"
        arguments.update(
            dry_run=False, expected_updated_at=payload["expected_updated_at"]
        )
        saved = await client.call_tool(tool, arguments)
        assert not saved.isError, saved
        assert json.loads(saved.content[0].text)["status"] == "applied"
        malformed = await client.call_tool(tool, arguments | {"dry_run": "false"})
        assert malformed.isError
