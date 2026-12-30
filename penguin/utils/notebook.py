"""Local stateful notebook sessions and legacy named-process attachment."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from typing import TYPE_CHECKING

from penguin.system.execution_context import get_current_execution_context_dict
from penguin.system.tool_environment import (
    build_tool_environment,
    hosted_tools_enabled,
    resolve_tool_cwd,
)
from penguin.tools.process_tools import process_owner
from penguin.utils.named_processes import ProcessManager
from penguin.utils.notebook_kernel import NotebookKernels, NotebookWorkerError

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["NotebookExecutor", "notebook_denial"]


def notebook_denial(manager: object | None = None) -> str | None:
    """Reject local-only execution before constructing an interpreter."""
    if hosted_tools_enabled():
        return "Error: Notebook Python is disabled in hosted mode."
    from penguin.core_runtime.isolation import runtime_isolated

    if runtime_isolated():
        return "Error: Notebook Python is disabled in isolated runtimes."
    from penguin.security.archive_policy import protected_command_scope

    if protected_command_scope(manager):
        return "Error: Notebook Python is disabled in protected command mode."
    return None


class NotebookExecutor:
    """Run cells in private local interpreters, leaving the calling process intact."""

    def __init__(self, workspace: str | Path | None = None) -> None:
        if workspace is None:
            from penguin.config import WORKSPACE_PATH

            workspace = WORKSPACE_PATH
        self.original_dir = os.getcwd()
        self.active_directory = str(workspace)
        self.process_manager = ProcessManager()
        self._active: dict[tuple[str, str], str] = {}
        self._kernels = NotebookKernels()

    @property
    def current_process(self) -> str | None:
        return self._active.get(process_owner(get_current_execution_context_dict()))

    @current_process.setter
    def current_process(self, name: str | None) -> None:
        owner = process_owner(get_current_execution_context_dict())
        if name is None:
            self._active.pop(owner, None)
        else:
            self._active[owner] = name

    def execute_code(
        self,
        code: str,
        *,
        directory: str | None = None,
        timeout_seconds: int = 300,
    ) -> str:
        """Run one local cell. Discard a failed kernel without replaying the cell."""
        denied = notebook_denial()
        if denied:
            return denied
        try:
            return self._kernels.run(
                code,
                directory or self.active_directory,
                deadline=time.monotonic() + max(0, timeout_seconds),
            )
        except TimeoutError:
            return json.dumps(
                {
                    "error": "timeout",
                    "tool": "code_execution",
                    "timeout_seconds": timeout_seconds,
                }
            )
        except (OSError, ValueError, NotebookWorkerError, subprocess.SubprocessError):
            return "Error: Notebook worker unavailable. Check Python and cell size."

    def execute_shell(self, command: str) -> str:
        """Run the compatibility shell only where local process policy permits."""
        from penguin.security.archive_policy import protected_command_scope

        if protected_command_scope():
            return "Error: The notebook shell is disabled in protected command mode."
        env = build_tool_environment()
        env.update(TERM="dumb", NO_COLOR="1", RICH_NO_MARKUP="1")
        try:
            result = subprocess.run(
                command if os.name == "nt" else ["bash", "-c", command],
                shell=os.name == "nt",
                capture_output=True,
                text=True,
                errors="replace",
                cwd=resolve_tool_cwd(None, default=self.active_directory),
                env=env,
                timeout=300,
                check=False,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return "Error executing shell command"
        output = []
        if result.stdout:
            output.append(result.stdout.strip())
        if result.stderr:
            output.append(f"Stderr:\n{result.stderr.strip()}")
        if result.returncode:
            output.append(f"Exit status {result.returncode}")
        return "\n".join(output) if output else "Command executed successfully"

    async def enter_process(self, name: str) -> str:
        """Select an owned interactive process."""
        if await self.process_manager.enter_process(name):
            self.current_process = name
            return f"Entered process '{name}'"
        return f"Failed to enter process '{name}'"

    async def send_command(self, command: str) -> str:
        """Send a command through the selected managed pipe."""
        name = self.current_process
        if not name:
            return "Not currently in any process"
        return await self.process_manager.send_command(name, command)

    async def exit_process(self) -> str:
        """Detach while keeping the managed process running."""
        name = self.current_process
        if not name:
            return "Not currently in any process"
        result = await self.process_manager.exit_process(name)
        self.current_process = None
        return result

    async def close(self) -> None:
        """Release private kernels and named processes."""
        self._active.clear()
        await asyncio.to_thread(self._kernels.close)
        await self.process_manager.close()
