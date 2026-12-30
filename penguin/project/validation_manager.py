"""Evidence-based pytest validation for project workflows."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

from penguin.system.tool_environment import build_tool_environment, hosted_tools_enabled

from .exceptions import ValidationError
from .gate_commands import command_line, run_check

if TYPE_CHECKING:
    from .gate_commands import CheckTools
    from .models import Task

__all__ = ["ValidationManager"]

logger = logging.getLogger(__name__)

_MAX_REPORT_BYTES = 8 * 1024 * 1024
_MAX_OUTPUT_BYTES = 8192


def _read_counts(report: Path) -> tuple[int, int]:
    """Count executed cases. A zero exit code alone also permits all-skipped runs."""
    if not report.is_file() or report.is_symlink():
        return 0, 0
    with report.open("rb") as stream:
        data = stream.read(_MAX_REPORT_BYTES + 1)
    if len(data) > _MAX_REPORT_BYTES or b"<!DOCTYPE" in data or b"\0" in data:
        raise ValidationError("Invalid or oversized test report")
    root = ET.fromstring(data)
    if root.tag not in {"testsuite", "testsuites"}:
        raise ValidationError("Invalid pytest report")
    count = failed = 0
    for case in root.iter("testcase"):
        if case.find("skipped") is not None:
            continue
        count += 1
        if case.find("failure") is not None or case.find("error") is not None:
            failed += 1
    return count, failed


class ValidationManager:
    """Run targeted or workspace tests and retain bounded execution evidence."""

    def __init__(self, workspace_path: str | Path, *, tools: CheckTools | None = None):
        self.workspace_path = Path(workspace_path).resolve()
        self.tools = tools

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
        try:
            targets = self._targets(changed_files)
            evidence.update(targeted=bool(targets), test_files_to_run=targets)
            with tempfile.TemporaryDirectory(prefix="penguin-check-") as tmp:
                report = Path(tmp) / "results.xml"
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
                count, failed = await asyncio.to_thread(_read_counts, report)
            passed = code == 0 and count > 0 and failed == 0
            evidence.update(
                tests_run=count > 0, tests_passed=passed, executed=count, failed=failed
            )
            if passed:
                summary = "Tests passed."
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

        validated = evidence["tests_passed"]
        criteria = [
            {
                "criterion": criterion,
                "status": "covered_by_test_evidence" if validated else "unchecked",
            }
            for criterion in getattr(task, "acceptance_criteria", []) or []
        ]
        return {
            "validated": validated,
            "summary": summary,
            "details": (
                f"pytest exit code: {evidence['pytest_exit_code']}\n"
                f"Executed: {evidence['executed']}. Failed: {evidence['failed']}."
            ),
            "evidence": evidence,
            "review_required": bool(criteria),
            "acceptance_criteria_results": criteria,
            "acceptance_criteria_gate_passed": validated or not criteria,
        }
