"""Markdown shorthand and structured input must resolve the same graph."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from penguin.project.blueprint_parser import BlueprintParseError, BlueprintParser
from penguin.project.manager import ProjectManager
from penguin.project.models import DependencyPolicy, TaskDependency

if TYPE_CHECKING:
    from pathlib import Path

_HEADER = """
---
title: Authoring
project_key: DOC
---

## Tasks

- [ ] <A> Complete
- [ ] <B> Review
- [ ] <C> Generate
- [ ] <D> Consume
"""


def test_indented_policies_yield_the_same_graph_as_yaml_and_json(
    tmp_path: Path,
) -> None:
    parser = BlueprintParser()
    markdown = parser.parse_markdown(
        _HEADER
        + """  - Depends:
    - <A>
    - B
      policy: review_ready_ok
    - <C>
      policy: artifact_ready
      artifact_key: 'client'
  - Acceptance: tests run
  - Description: consume the client
""",
        source="example.md",
    )
    item = markdown.items[-1]
    assert item.source_line == 12
    assert item.acceptance_criteria == ["tests run"]
    assert item.description == "consume the client"
    assert item.depends_on == ["A", "B", "C"]
    assert item.dependency_specs == [
        TaskDependency("A"),
        TaskDependency("B", DependencyPolicy.REVIEW_READY_OK),
        TaskDependency("C", DependencyPolicy.ARTIFACT_READY, "client"),
    ]
    assert "BP-LINT-102" not in [
        d.code for d in parser.lint_blueprint(markdown).diagnostics
    ]
    data = {
        "tasks": [
            {
                "id": "D",
                "title": "Consume",
                "depends_on": ["A"],
                "dependencies": ["B"],
                "dependency_specs": [
                    {"task_id": "B", "policy": "review_ready_ok"},
                    {
                        "task_id": "C",
                        "policy": "artifact_ready",
                        "artifact_key": "client",
                    },
                ],
            }
        ]
    }
    for parse in (parser.parse_json, parser.parse_yaml):
        [other] = parse(json.dumps(data)).items
        assert other.depends_on == item.depends_on
        assert other.dependency_specs == item.dependency_specs
    manager = ProjectManager(tmp_path)
    project_id = manager.sync_blueprint(markdown)["project_id"]
    saved = {
        task.blueprint_id: task
        for task in ProjectManager(tmp_path).list_tasks(project_id)
    }
    assert saved["D"].dependencies == [saved[name].id for name in "ABC"]
    assert saved["D"].dependency_specs[-1].artifact_key == "client"


def test_plain_csv_and_explicit_list_combine_with_shorthand_without_dropping_ids() -> (
    None
):
    item = (
        BlueprintParser()
        .parse_markdown(
            _HEADER
            + """  - Depends: <A>, B
  - Depends:
    - <C>
      policy: artifact_ready
      artifact_key: client
  - Dependency Specs:
    - task_id: <B>
      policy: review_ready_ok
    - task_id: <C>
      policy: artifact_ready
      artifact_key: client
"""
        )
        .items[-1]
    )
    assert item.depends_on == ["A", "B", "C"]
    assert item.dependency_specs == [
        TaskDependency("A"),
        TaskDependency("B", DependencyPolicy.REVIEW_READY_OK),
        TaskDependency("C", DependencyPolicy.ARTIFACT_READY, "client"),
    ]


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("    - A\n      policy: wrong", "003"),
        ("    - A\n      policy: artifact_ready\n      artifact_key: ''", "004"),
        (
            "    - A\n      policy: review_ready_ok\n"
            "    - A\n      policy: completion_required",
            "006",
        ),
        (
            "    - A\n      policy: review_ready_ok\n      policy: review_ready_ok",
            "007",
        ),
        ("    - A\n      policy: review_ready_ok\n      artifact_key: key", "007"),
        ("    - A\n      artifact_key: key", "007"),
        ("    - A\n      poilcy: review_ready_ok", "007"),
        ("    - A\n    policy: review_ready_ok", "007"),
        ("    - A\n  policy: review_ready_ok", "007"),
        ("    - A\n  - <B>", "007"),
        ("    - A\n      - B", "007"),
        ("    - A\n      task_id: B", "007"),
        ("    - A|review_ready_ok", "007"),
        ("    - A:review_ready_ok", "007"),
        ("    - A when review is ready", "007"),
        ("    - <A", "007"),
        ("    - A>", "007"),
        ("    - A\n      policy:", "007"),
        ("    policy: review_ready_ok", "007"),
        ("", "007"),
    ],
)
def test_malformed_markdown_dependency_is_never_discarded(body: str, code: str) -> None:
    with pytest.raises(BlueprintParseError) as failure:
        BlueprintParser().parse_markdown(
            _HEADER + "  - Depends:\n" + body, source="example.md"
        )
    assert failure.value.code == "BP-PARSE-" + code
    assert failure.value.line >= 13
    assert failure.value.suggestion


@pytest.mark.parametrize(
    "fields",
    [
        "  - Depends: A,,B",
        "  - Depends: A|review_ready_ok",
        "  - Depends: A\n    policy: review_ready_ok",
        "  - Depends: A\n  - Dependency Specs:\n"
        "    - task_id: B\n      policy: review_ready_ok",
        "  - Depends: A\n  - Dependency Specs:\n    - task_id: A\n      policy: typo",
        "  - Depends: A\n## Tasks\n- [ ] <E> New",
    ],
)
def test_bad_csv_or_legacy_specs_are_rejected(fields: str) -> None:
    with pytest.raises(BlueprintParseError):
        BlueprintParser().parse_markdown(_HEADER + fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"dependency_specs": {"task_id": "A"}},
        {"dependency_specs": [None]},
        {"dependency_specs": ["A"]},
        {"dependency_specs": [{"task_id": 1, "policy": "review_ready_ok"}]},
        {"dependency_specs": [{"task_id": "A", "policy": "wrong"}]},
        {"dependency_specs": [{"task_id": "A", "policy": "artifact_ready"}]},
        {
            "dependency_specs": [
                {"task_id": "A", "policy": "artifact_ready", "artifact_key": False}
            ]
        },
        {
            "dependency_specs": [
                {"task_id": "A", "policy": "review_ready_ok", "extra": "ignored"}
            ]
        },
        {"dependency_specs": [{"task_id": "A"}]},
        {
            "dependency_specs": [
                {"task_id": "A", "policy": "review_ready_ok"},
                {"task_id": "A", "policy": "completion_required"},
            ]
        },
        {"depends_on": "A"},
        {"depends_on": ["A:review_ready_ok"]},
        {"dependencies": None},
        {"depends_on": [False]},
    ],
)
def test_invalid_structured_input_produces_only_coded_parse_errors(
    fields: dict[str, Any],
) -> None:
    parser = BlueprintParser()
    for parse in (parser.parse_yaml, parser.parse_json):
        with pytest.raises(BlueprintParseError) as failure:
            parse(json.dumps({"tasks": [{"id": "B", **fields}]}))
        assert failure.value.code
        assert failure.value.suggestion


def test_repeated_keys_cannot_overwrite_an_existing_policy() -> None:
    parser = BlueprintParser()
    content = '{"tasks":[{"id":"A","depends_on":["B"],"depends_on":[]}]}'
    for parse in (parser.parse_yaml, parser.parse_json):
        with pytest.raises(BlueprintParseError, match="Duplicate Blueprint field"):
            parse(content)
        with pytest.raises(BlueprintParseError, match="both items and tasks"):
            parse('{"tasks":[],"items":[]}')
