"""Bind each acceptance criterion to a named observation or a human review."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .artifacts import artifact_ready
from .exceptions import ValidationError

if TYPE_CHECKING:
    from pathlib import Path

    from .models import Task

__all__ = ["AcceptancePlan", "Verification", "verify"]

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


@dataclass(frozen=True)
class AcceptancePlan:
    """Only task authors select checks. Execution output cannot invent bindings."""

    requirements: tuple[tuple[str, str, str | int | None], ...]
    recipe: str | None

    @classmethod
    def for_task(cls, task: Task) -> AcceptancePlan:
        """Validate author-supplied criteria before any test command runs."""
        return cls.parse(
            getattr(task, "acceptance_criteria", []),
            getattr(task, "metadata", {}).get("acceptance_checks", {}),
            getattr(task, "recipe", None),
        )

    @classmethod
    def parse(
        cls,
        criteria: list[str],
        bindings: dict[str, Any],
        recipe: str | None,
    ) -> AcceptancePlan:
        """Require exact, unambiguous names and one finite check per criterion."""
        if (
            not isinstance(criteria, list)
            or len(criteria) > 256
            or (
                recipe is not None
                and (not isinstance(recipe, str) or not recipe.strip())
            )
            or any(
                not isinstance(c, str) or not c.strip() or len(c) > 4096
                for c in criteria
            )
            or len(set(criteria)) != len(criteria)
            or not isinstance(bindings, dict)
            or not bindings.keys() <= set(criteria)
        ):
            raise ValidationError("Invalid or ambiguous acceptance criteria or checks")
        requirements = []
        for criterion in criteria:
            if criterion not in bindings:
                requirements.append((criterion, "manual", None))
                continue
            rule = bindings[criterion]
            if not isinstance(rule, dict) or len(rule) != 1:
                raise ValidationError("Expected one acceptance check per criterion")
            source, target = next(iter(rule.items()))
            if source == "pytest":
                valid = (
                    isinstance(target, str)
                    and len(target) <= 1024
                    and "::" in target
                    and all(p.strip() for p in target.split("::", 1))
                )
            elif source == "recipe_step":
                valid = type(target) is int and 0 < target <= 10_000 and bool(recipe)
            elif source == "artifact":
                valid = isinstance(target, str) and _KEY.fullmatch(target) is not None
            else:
                valid = False
            if not valid:
                raise ValidationError("Invalid acceptance check source or target")
            requirements.append((criterion, source, target))
        if (
            len({target for _, source, target in requirements if source == "artifact"})
            > 8
        ):
            raise ValidationError(
                "At most eight distinct artifacts can gate one review"
            )
        return cls(tuple(requirements), recipe)

    @property
    def signature(self) -> str:
        """Detect changes to criteria, test selectors or recipe between phases."""
        raw = json.dumps([self.requirements, self.recipe])
        return hashlib.sha256(raw.encode()).hexdigest()

    @property
    def cases(self) -> set[str]:
        """Collect only requested test identities, never the whole private report."""
        return {
            str(target) for _, source, target in self.requirements if source == "pytest"
        }


@dataclass(frozen=True)
class Verification:
    """A successful gate may still leave free text for the reviewer to assess."""

    checks: list[dict[str, Any]]

    @property
    def manual_count(self) -> int:
        return sum(item["status"] == "manual_review" for item in self.checks)

    @property
    def ready(self) -> bool:
        return all(
            item["status"] in {"verified", "manual_review"} for item in self.checks
        )

    @property
    def test_ready(self) -> bool:
        return not any(item["status"] == "unchecked" for item in self.checks)

    def result(self) -> dict[str, Any]:
        """Keep queue admission separate from claims of automated coverage."""
        return {
            "acceptance_criteria_results": self.checks,
            "acceptance_criteria_gate_passed": self.ready,
            "acceptance_fully_verified": self.ready and not self.manual_count,
            "manual_review_count": self.manual_count,
        }


def verify(
    plan: AcceptancePlan,
    *,
    passed_cases: list[str],
    workspace: Path | None = None,
    task: Task | None = None,
    usage_steps: int = 0,
) -> Verification:
    """At TEST, defer later checks. At VERIFY, require actual current evidence."""
    if (
        not isinstance(passed_cases, list)
        or not all(isinstance(case, str) for case in passed_cases)
        or len(passed_cases) != len(set(passed_cases))
        or not set(passed_cases) <= plan.cases
        or type(usage_steps) is not int
        or usage_steps < 0
    ):
        raise ValidationError("Invalid test or usage evidence")
    checks: list[dict[str, Any]] = []
    receipts: dict[str, str] = {}
    for criterion, source, target in plan.requirements:
        check: dict[str, Any] = {"criterion": criterion, "source": source}
        if source == "manual":
            check["status"] = "manual_review"
        elif source == "pytest":
            check["case"] = target
            check["status"] = "verified" if target in passed_cases else "unchecked"
        elif task is None:
            check["status"] = "pending"
        elif source == "recipe_step":
            check["step"] = target
            check["status"] = "verified" if usage_steps >= target else "unchecked"
        else:
            key = str(target)
            if key not in receipts:
                if workspace is None or not artifact_ready(workspace, task, key):
                    raise ValidationError(
                        "Required artifact evidence is missing or stale"
                    )
                artifact = next(a for a in task.artifact_evidence if a.key == key)
                receipts[key] = artifact.metadata["_verification"]
            check.update(status="verified", key=key, receipt=receipts[key])
        checks.append(check)
    return Verification(checks)
