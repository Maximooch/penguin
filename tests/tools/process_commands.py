"""Portable child commands for tests that exercise the real shell and pipes."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys

__all__ = [
    "ECHO_STDIN",
    "QUIET_COMMAND",
    "WAIT_FOR_INPUT",
    "python_command",
    "write_stdout",
]


def python_command(source: str, *args: str) -> str:
    """Use the active test interpreter with unbuffered UTF-8 output."""
    argv = [sys.executable, "-u", "-X", "utf8", "-c", source, *args]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def write_stdout(text: str) -> str:
    """Write exact bytes without a shell-specific printf or newline."""
    return python_command(f"import sys; sys.stdout.write({text!r})")


WAIT_FOR_INPUT = python_command("import sys; sys.stdin.readline()")
ECHO_STDIN = python_command(
    "for line in open(0, encoding='utf-8'): print(line, end='')"
)
QUIET_COMMAND = python_command("import time; time.sleep(5)")
