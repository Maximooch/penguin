"""Task-authored acceptance checks retain their type, source and claim ownership."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from penguin.project.blueprint_parser import BlueprintParseError, BlueprintParser
from penguin.project.exceptions import ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import BlueprintItem
from penguin.project.verification import AcceptancePlan

if TYPE_CHECKING:
    from pathlib import Path

_CHECKS = {
    "Healthy": {"pytest": "api.Test::test_ok"},
    "Starts": {"recipe_step": 2},
    "Exported": {"artifact": "client"},
}


def task_data() -> dict[str, Any]:
    return {
        "id": "BUILD-1",
        "title": "Build",
        "description": "Bundle",
        "acceptance_criteria": [*_CHECKS, "Copy is clear"],
        "acceptance_checks": _CHECKS,
        "recipe": "start",
    }


@pytest.mark.parametrize("extension", ["yaml", "json"])
def test_blueprint_load_sync_restart_and_changes(
    tmp_path: Path, extension: str
) -> None:
    document = {
        "title": "Build",
        "project_key": "BUILD",
        "recipes": [{"name": "start", "steps": [{"shell": "one"}, {"shell": "two"}]}],
        "tasks": [task_data()],
    }
    file = tmp_path / f"build.{extension}"
    file.write_text((yaml.safe_dump if extension == "yaml" else json.dumps)(document))
    parsed = BlueprintParser(base_path=tmp_path).parse_file(file)
    item = parsed.items[0]
    assert item.acceptance_checks == _CHECKS
    assert BlueprintItem.from_dict(item.to_dict()).acceptance_checks == _CHECKS
    manager = ProjectManager(tmp_path)
    project_id = manager.sync_blueprint(parsed)["project_id"]
    [task] = ProjectManager(tmp_path).list_tasks(project_id)
    assert task.metadata["acceptance_checks"] == _CHECKS
    assert AcceptancePlan.for_task(task).cases == {"api.Test::test_ok"}
    assert manager.resolve_task_recipe(task.id) == document["recipes"][0]

    item.acceptance_checks = {"Starts": {"recipe_step": 1}}
    manager.sync_blueprint(parsed, project_id)
    assert (
        manager.get_task(task.id).metadata["acceptance_checks"]
        == item.acceptance_checks
    )
    manager.claim_task(task.id, owner="worker")
    item.acceptance_checks = {}
    with pytest.raises(ValidationError, match="verified criteria"):
        manager.sync_blueprint(parsed, project_id)
    assert manager.release_task_claim(task.id, "worker")
    manager.sync_blueprint(parsed, project_id)
    assert "acceptance_checks" not in manager.get_task(task.id).metadata


@pytest.mark.parametrize(
    "bad",
    [
        None,
        ["unchecked"],
        {"Unknown": {"artifact": "bundle"}},
        {"Starts": {"recipe_step": "1"}},
        {"Exported": {"shell": "command"}},
        {"Healthy": {"pytest": "test_ok"}},
        {"Healthy": {"pytest": "api::test_ok", "recipe_step": 1}},
    ],
)
def test_invalid_bindings_are_rejected_before_task_creation(
    tmp_path: Path, bad: object
) -> None:
    definition = {**task_data(), "acceptance_checks": bad}
    with pytest.raises(BlueprintParseError) as exc:
        BlueprintParser(base_path=tmp_path).parse_json(
            json.dumps({"tasks": [definition]})
        )
    assert exc.value.code == "BP-PARSE-013"
    assert exc.value.task_id == "BUILD-1"
    manager = ProjectManager(tmp_path)
    with pytest.raises(ValidationError):
        manager.create_task(
            "Build",
            "Bundle",
            recipe="start",
            acceptance_criteria=list(_CHECKS),
            acceptance_checks=bad,
        )
    assert not manager.list_tasks()


def test_direct_project_recipe_uses_the_saved_workspace_source(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    recipe = {"name": "smoke", "steps": [{"shell": "offline test"}]}
    (tmp_path / "checks.yaml").write_text(yaml.safe_dump({"recipes": [recipe]}))
    task = manager.create_task(
        "Run",
        "Check",
        recipe="smoke",
        blueprint_source="checks.yaml",
        acceptance_criteria=["Starts"],
        acceptance_checks={"Starts": {"recipe_step": 1}},
    )
    assert manager.resolve_task_recipe(task.id) == recipe
    assert "recipe" not in manager.get_task(task.id).metadata
