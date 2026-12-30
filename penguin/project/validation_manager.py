"""Collect test outcomes and verify current project evidence before review."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import stat
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from penguin.runtime.verification import verify_claim
from penguin.system.tool_environment import build_tool_environment, hosted_tools_enabled
from penguin.tools.core.file_reads import open_no_follow

from .exceptions import ValidationError
from .gate_commands import command_line, run_check
from .verification import AcceptancePlan, Verification, verify

if TYPE_CHECKING:
    from .gate_commands import CheckTools
    from .models import Task
    from .storage import ProjectStorage

__all__ = ["ValidationManager"]

logger = logging.getLogger(__name__)

_MAX_REPORT_BYTES = 8 * 1024 * 1024
_MAX_OUTPUT_BYTES = 8192


def _read_counts(report: Path, requested: set[str]) -> tuple[int, int, list[str]]:
    """Count executed cases and retain only unambiguous, requested test matches."""
    try:
        with open_no_follow(report) as descriptor:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValidationError("Invalid test report file")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                data = stream.read(_MAX_REPORT_BYTES + 1)
    except FileNotFoundError:
        return 0, 0, []
    if len(data) > _MAX_REPORT_BYTES or b"<!DOCTYPE" in data or b"\0" in data:
        raise ValidationError("Invalid or oversized test report")
    root = ET.fromstring(data)
    if root.tag not in {"testsuite", "testsuites"}:
        raise ValidationError("Invalid pytest report")
    count = failed = 0
    matched = set()
    for case in root.iter("testcase"):
        name = case.get("name")
        if not name or not name.strip():
            raise ValidationError("Missing test case name")
        if case.find("skipped") is not None:
            continue
        count += 1
        if case.find("failure") is not None or case.find("error") is not None:
            failed += 1
            continue
        identity = f"{case.get('classname', '')}::{name}"
        if identity in requested:
            if identity in matched:
                raise ValidationError("Ambiguous test case identity")
            matched.add(identity)
    return count, failed, sorted(matched)


class ValidationManager:
    """Run targeted or workspace tests and retain bounded execution evidence."""

    def __init__(self, workspace_path: str | Path, *, tools: CheckTools | None = None):
        self.workspace_path = Path(workspace_path).resolve()
        self.tools = tools

    @staticmethod
    async def verify_task_completion(
        storage: ProjectStorage, task_id: str, owner: str
    ) -> dict[str, Any]:
        """Evaluate the current claim's tests, usage steps and artifacts at VERIFY."""
        return await asyncio.to_thread(verify_claim, storage, task_id, owner)

    def _targets(self, paths: list[str]) -> list[str]:
        targets = []
        for name in paths:
            if not isinstance(name, str) or not name.strip():
                raise ValidationError("Invalid changed file")
            path = Path(name.replace("\\", "/"))
            if (
                path.is_absolute()
                or PureWindowsPath(name).drive
                or ".." in path.parts
                or not (self.workspace_path / path)
                .resolve()
                .is_relative_to(self.workspace_path)
            ):
                raise ValidationError("Changed file outside the project")
            if path.suffix == ".py" and (
                path.name.startswith("test_") or path.name.endswith("_test.py")
            ):
                targets.append("./" + path.as_posix())
        return list(dict.fromkeys(targets))

    async def _local_pytest(self, argv: list[str]) -> tuple[int, str, str]:
        """Run fixed argv for trusted local library callers without a Penguin core."""
        if hosted_tools_enabled():
            raise ValidationError("Hosted validation requires a tool manager")
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            process = await asyncio.create_subprocess_exec(
                *argv,
                env=build_tool_environment(),
                cwd=self.workspace_path,
                stdout=out,
                stderr=err,
                start_new_session=(os.name == "posix"),
            )
            try:
                await asyncio.wait_for(process.communicate(), timeout=300)
            except (TimeoutError, asyncio.CancelledError):
                if process.returncode is None:
                    try:
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                raise
            out.seek(0)
            err.seek(0)
            return (
                process.returncode,
                out.read(_MAX_OUTPUT_BYTES).decode(errors="replace"),
                err.read(_MAX_OUTPUT_BYTES).decode(errors="replace"),
            )

    async def validate_task_completion(
        self, task: Task, changed_files: list[str]
    ) -> dict[str, Any]:
        """Require a clean exit, an intact report and at least one executed test."""
        evidence: dict[str, Any] = {
            "changed_files": changed_files,
            "test_files_to_run": [],
            "targeted": False,
            "pytest_available": True,
            "pytest_exit_code": None,
            "stdout": "",
            "stderr": "",
            "tests_run": False,
            "tests_passed": False,
            "executed": 0,
            "failed": 0,
        }
        summary = "Tests failed."
        checks = Verification(
            [
                {"criterion": criterion, "status": "unchecked"}
                for criterion in getattr(task, "acceptance_criteria", []) or []
            ]
        )
        try:
            plan = AcceptancePlan.for_task(task)
            targets = self._targets(changed_files)
            evidence.update(targeted=bool(targets), test_files_to_run=targets)
            with tempfile.TemporaryDirectory(prefix="penguin-check-") as tmp:
                report = Path(tmp).resolve() / "results.xml"
                argv = [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "junit_logging=no",
                    f"--junitxml={report}",
                    *targets,
                ]
                evidence["command"] = argv
                if self.tools is None:
                    code, stdout, stderr = await self._local_pytest(argv)
                    evidence.update(stdout=stdout, stderr=stderr)
                else:
                    code = await run_check(
                        self.tools, self.workspace_path, command_line(argv), timeout=300
                    )
                evidence["pytest_exit_code"] = code
                count, failed, matched = await asyncio.to_thread(
                    _read_counts, report, plan.cases
                )
            passed = type(code) is int and code == 0 and count > 0 and failed == 0
            evidence.update(
                tests_run=count > 0, tests_passed=passed, executed=count, failed=failed
            )
            if passed:
                evidence["passed_cases"] = matched
                evidence["acceptance_plan"] = plan.signature
                checks = verify(plan, passed_cases=matched)
                summary = (
                    "Tests passed."
                    if checks.test_ready
                    else "A required pytest case did not execute and pass."
                )
            elif code == 5:
                summary = "No tests found to run."
            elif code == 0:
                summary = "Missing passing test evidence."
            elif "No module named pytest" in evidence["stderr"]:
                evidence["pytest_available"] = False
                summary = "Validation failed: pytest not found."
        except FileNotFoundError:
            evidence["pytest_available"] = False
            summary = "Validation failed: pytest not found."
        except TimeoutError:
            summary = "Tests timed out."
        except (ValidationError, OSError, ValueError, ET.ParseError) as exc:
            logger.warning("Test evidence unavailable (%s)", type(exc).__name__)
            summary = "Could not verify test execution."

        validated = evidence["tests_passed"] and checks.test_ready
        return {
            "validated": validated,
            "summary": summary,
            "details": (
                f"pytest exit code: {evidence['pytest_exit_code']}\n"
                f"Executed: {evidence['executed']}. Failed: {evidence['failed']}."
            ),
            "evidence": evidence,
            "review_required": bool(checks.checks),
            **checks.result(),
        }
