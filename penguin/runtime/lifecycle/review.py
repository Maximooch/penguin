"""The task review contract, independent of engines, databases and execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from penguin.project.models import Task

__all__ = ["Evidence", "Readiness", "ReviewPolicy", "evaluate_review_readiness"]

_CODE = {"code", "implementation", "bugfix", "refactor", "feature", "api", "ui"}
_INTERACTIVE = {"feature", "api", "ui", "user_facing"}


@dataclass(frozen=True)
class Evidence:
    """One execution result, manual report or explicit explanation of a gap."""

    evidence_type: str
    status: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class ReviewPolicy:
    """Describe deliverables using declared task fields and observed changes."""

    criteria: tuple[str, ...] = ()
    implementation: bool = False
    usage_required: bool = False
    recipe: str | None = None

    @classmethod
    def for_task(cls, task: Task, *, changed: bool) -> ReviewPolicy:
        """Never guess applicability from words in the prompt or model reply."""
        labels = {
            str(label).strip().lower()
            for label in [
                *task.tags,
                task.metadata.get("task_type"),
                task.metadata.get("type"),
                task.metadata.get("kind"),
            ]
        }
        usage = bool(labels & _INTERACTIVE or task.metadata.get("usage_required"))
        return cls(
            criteria=tuple(task.acceptance_criteria),
            implementation=bool(
                labels & _CODE
                or task.blueprint_id
                or changed
                or usage
                or task.metadata.get("implementation")
            ),
            usage_required=bool(usage or task.recipe),
            recipe=task.recipe,
        )

    @property
    def needs_testing(self) -> bool:
        """Require a test result or an explicit reason for skipping tests."""
        return bool(self.implementation or self.criteria or self.usage_required)


@dataclass(frozen=True)
class Readiness:
    """All failed requirements, so the submitter can resolve them together."""

    issues: tuple[str, ...]

    @property
    def ready(self) -> bool:
        """True only when every category has a complete outcome."""
        return not self.issues


def _text(value: Any, limit: int = 4096) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _paths(paths: Any) -> bool:
    return (
        isinstance(paths, (list, tuple))
        and 0 < len(paths) <= 1000
        and all(
            _text(name, 1024)
            and "\x00" not in name
            and not PureWindowsPath(name).anchor
            and not PurePosixPath(name).anchor
            and PureWindowsPath(name).parts
            and ".." not in PureWindowsPath(name).parts
            for name in paths
        )
    )


def _valid_test(item: Evidence) -> bool:
    fields = item.payload
    timestamp = fields.get("timestamp")
    if not _text(timestamp, 64):
        return False
    try:
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    executed = fields.get("executed")
    return (
        item.status in {"validated", "reported"}
        and _text(fields.get("command"))
        and type(fields.get("exit_code")) is int
        and fields["exit_code"] == 0
        and _text(fields.get("summary"))
        and (
            (executed is None and item.status == "reported")
            or (type(executed) is int and executed > 0)
        )
    )


def _acceptance(
    item: Evidence, criteria: tuple[str, ...], test: Evidence, usage: Evidence
) -> bool:
    checks = item.payload.get("checks")
    if not criteria:
        return item.status == "not_applicable" and _text(item.payload.get("reason"))
    if not isinstance(checks, list) or len(checks) != len(criteria):
        return False
    manual = False
    for criterion, check in zip(criteria, checks):
        if not isinstance(check, dict) or check.get("criterion") != criterion:
            return False
        if item.status in {"validated", "review_required"}:
            source = check.get("source")
            if source == "manual" and check.get("status") == "manual_review":
                manual = True
            elif check.get("status") != "verified":
                return False
            elif source == "pytest":
                if (
                    test.status != "validated"
                    or not _valid_test(test)
                    or not _text(check.get("case"))
                    or check["case"] not in test.payload.get("passed_cases", [])
                ):
                    return False
            elif source == "recipe_step":
                if (
                    usage.status != "validated"
                    or type(check.get("step")) is not int
                    or type(usage.payload.get("steps")) is not int
                    or not 1 <= check["step"] <= usage.payload["steps"]
                ):
                    return False
            elif source == "artifact":
                if not _text(check.get("key")) or not _text(check.get("receipt")):
                    return False
            else:
                return False
        elif (
            item.status != "reported"
            or check.get("status") != "pass"
            or not _text(check.get("summary"))
        ):
            return False
    return manual == (item.status == "review_required")


def evaluate_review_readiness(
    policy: ReviewPolicy, evidence: Iterable[Evidence]
) -> Readiness:
    """Require exactly one outcome per category for this attempt."""
    issues: list[str] = []
    records: dict[str, Evidence] = {}
    for item in evidence:
        if item.evidence_type in records:
            issues.append(f"duplicate {item.evidence_type} evidence")
        records[item.evidence_type] = item

    def get(key: str) -> Evidence:
        return records.get(key, Evidence(key, "missing", {}))

    run = get("run")
    if (
        run.status not in {"recorded", "reported"}
        or not _text(run.payload.get("run_id"))
        or not _text(run.payload.get("summary"))
    ):
        issues.append("run evidence")
    change = get("change")
    if change.status == "not_applicable":
        if not _text(change.payload.get("reason")):
            issues.append("change reason")
    elif (
        change.status not in {"recorded", "reported"}
        or not _paths(change.payload.get("paths"))
        or not _text(change.payload.get("summary"))
    ):
        issues.append("change evidence")
    test = get("test")
    omitted = get("not_tested")
    if "test" in records:
        if not _valid_test(test) or "not_tested" in records:
            issues.append("passing test evidence")
    elif omitted.status != "not_tested" or not _text(omitted.payload.get("reason")):
        issues.append("test evidence or not_tested reason")
    usage = get("usage")
    if usage.status == "not_applicable":
        if policy.usage_required or not _text(usage.payload.get("reason")):
            issues.append("usage evidence")
    elif (
        usage.status not in {"validated", "reported"}
        or not _text(usage.payload.get("summary"))
        or (
            policy.recipe
            and (
                usage.status != "validated"
                or usage.payload.get("recipe") != policy.recipe
                or type(usage.payload.get("steps")) is not int
                or usage.payload["steps"] <= 0
            )
        )
    ):
        issues.append("usage evidence")
    if not _acceptance(get("acceptance"), policy.criteria, test, usage):
        issues.append("acceptance evidence")
    return Readiness(tuple(issues))
