"""The model cannot invent a citation or overrule a failed verification."""

from __future__ import annotations

import json

import pytest

from penguin.orchestration.dynamic.artifacts import (
    WorkflowArtifact,
    build_report,
    decide,
    parse_artifact,
    step_prompt,
)
from penguin.orchestration.dynamic.schema import WorkflowError, read_json


def _discovery(path: str = "src/code.py") -> WorkflowArtifact:
    return parse_artifact(
        workflow_id="audit",
        step_id="network",
        run_id="discovery",
        kind="explore",
        inputs=(),
        raw=json.dumps(
            {
                "findings": [
                    {
                        "id": name,
                        "title": name,
                        "path": path,
                        "line": 3,
                        "evidence": "quoted detail",
                    }
                    for name in ("proof", "maybe", "false")
                ]
            }
        ),
    )


def _votes(
    source: WorkflowArtifact, verdicts: dict, reviewer: str = "review"
) -> WorkflowArtifact:
    return parse_artifact(
        workflow_id="audit",
        step_id=reviewer,
        run_id=f"run_{reviewer}",
        kind=reviewer,
        inputs=(source,),
        raw=json.dumps(
            {
                "votes": [
                    {
                        "finding_id": f"network:{key}",
                        "verdict": value,
                        "reason": "review evidence",
                    }
                    for key, value in verdicts.items()
                ]
            }
        ),
    )


def test_disputes_cannot_cross_the_confirmed_report_boundary() -> None:
    source = _discovery()
    assert read_json(WorkflowArtifact, source.model_dump_json()) == source
    positive = {"proof": "verified", "maybe": "verified", "false": "verified"}
    first = _votes(source, positive)
    second = _votes(
        source, {**positive, "maybe": "unresolved", "false": "refuted"}, "refute"
    )
    with pytest.raises(WorkflowError, match="quorum"):
        decide((source, first), 2)
    with pytest.raises(WorkflowError, match="Duplicate"):
        decide((source, first, first), 2)
    decisions = decide((source, first, second), 2)
    prompt = step_prompt(
        objective="Audit",
        kind="synthesize",
        instructions="Rank",
        inputs=(first, second),
        decisions=decisions,
        feedback=(),
    )
    assert "network:proof" in prompt
    assert "network:maybe" not in prompt and "network:false" not in prompt
    assert decisions[0].votes == (first.artifact_id, second.artifact_id)
    assert decisions[0].source == source.artifact_id
    assert "quoted detail" not in repr(source.index())

    def synthesize(ids):
        return parse_artifact(
            workflow_id="audit",
            step_id="final",
            run_id="final",
            kind="synthesize",
            inputs=(first, second),
            decisions=decisions,
            raw=json.dumps(
                {
                    "priorities": [
                        {"finding_id": f"network:{key}", "recommendation": "Check this"}
                        for key in ids
                    ]
                }
            ),
        )

    for bad in ([], ["maybe"], ["false"], ["proof", "proof"], ["invented"]):
        with pytest.raises(WorkflowError):
            synthesize(bad)
    report = build_report(decisions, synthesize(["proof"]))
    assert [item.finding_id for item in report.verified] == ["network:proof"]
    assert [item.finding_id for item in report.unresolved] == ["network:maybe"]
    assert [item.finding_id for item in report.refuted] == ["network:false"]


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "./a.py",
        "/etc/passwd",
        "//remote/share",
        r"app\private",
        "C:secret",
        "src//a",
        "a.py:stream",
        "file\x00",
    ],
)
def test_only_portable_repository_relative_evidence_paths(path: str) -> None:
    with pytest.raises(WorkflowError):
        _discovery(path)


def test_handoff_must_cover_the_assigned_batch_and_no_other_workflow() -> None:
    source = _discovery()
    with pytest.raises(WorkflowError, match="assigned"):
        _votes(source, {"proof": "verified"})
    with pytest.raises(WorkflowError, match="provenance"):
        _votes(source.model_copy(update={"workflow_id": "other"}), {})
    with pytest.raises(WorkflowError, match="limit"):
        parse_artifact(
            workflow_id="audit",
            step_id="review",
            run_id="run",
            kind="review",
            inputs=(source,),
            raw="{}" + " " * 32768,
        )


def test_empty_discovery_is_valid_but_cannot_grow_in_synthesis() -> None:
    source = parse_artifact(
        workflow_id="audit",
        step_id="empty",
        run_id="run",
        kind="explore",
        inputs=(),
        raw='{"findings":[]}',
    )
    check = _votes(source, {})
    assert decide((source, check), 1) == ()
    with pytest.raises(WorkflowError, match="assigned"):
        parse_artifact(
            workflow_id="audit",
            step_id="final",
            run_id="run",
            kind="synthesize",
            inputs=(check,),
            decisions=(),
            raw=json.dumps(
                {
                    "priorities": [
                        {
                            "finding_id": "empty:surprise",
                            "recommendation": "invented",
                        }
                    ]
                }
            ),
        )
