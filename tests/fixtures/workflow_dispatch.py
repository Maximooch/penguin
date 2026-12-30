"""Offline test and usage dispatcher for workflow evidence checks."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

__all__ = ["Dispatcher"]

_CASE = '<testcase classname="api.TestHealth" name="test_ready"/>'
_OTHER = '<testcase classname="internal" name="test_private"/>'


class Dispatcher:
    """Provide the command protocol and file boundary without running a shell."""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.tests = 0
        self.steps = 0

    async def execute_tool_async(
        self, tool_name: str, arguments: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        assert tool_name == "execute_command"
        assert context["directory"]
        command = arguments["command"]
        code = 0
        if command == "private usage command":
            self.steps += 1
            if self.mode == "failed_step":
                code = 1
        else:
            self.tests += 1
            argv = shlex.split(command)
            assert argv[1:3] == ["-m", "pytest"]
            report = Path(
                next(
                    arg.split("=", 1)[1]
                    for arg in argv
                    if arg.startswith("--junitxml=")
                )
            )
            if self.mode == "missing_pytest":
                raise FileNotFoundError("pytest")
            if self.mode == "timeout":
                raise TimeoutError
            cases = {
                "no_tests": "",
                "unrelated": _OTHER,
                "skipped": _CASE.replace("/>", "><skipped/></testcase>") + _OTHER,
                "ambiguous": _CASE * 2,
                "bad_report": "<testcase/>",
                "failed_case": _CASE.replace("/>", "><failure/></testcase>") + _OTHER,
            }.get(self.mode, _CASE + _OTHER)
            if self.mode == "no_tests":
                code = 5
            if self.mode != "no_report":
                report.write_text(f"<testsuite>{cases}</testsuite>")
        return {"status": "completed", "process_status": "exited", "returncode": code}
