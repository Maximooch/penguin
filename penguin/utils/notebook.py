import io
import os
import threading
from contextlib import chdir, redirect_stderr, redirect_stdout

from penguin.runtime.action_execution import require_current_dispatch
from penguin.system.tool_environment import build_tool_environment, hosted_tools_enabled
from penguin.utils import FileMap
from penguin.utils.process_manager import ProcessManager

__all__ = ["NotebookExecutor"]

_CELL_LOCK = threading.RLock()


class NotebookExecutor:
    def __init__(self) -> None:
        from IPython.core.interactiveshell import InteractiveShell

        from penguin.config import WORKSPACE_PATH

        self.shell = InteractiveShell.instance()
        self.original_dir = os.getcwd()  # Track original directory
        self.process_manager = ProcessManager()
        self.current_process = None
        self.file_map = FileMap(WORKSPACE_PATH)
        self.active_directory = WORKSPACE_PATH  # Explicit workspace tracking

    def execute_code(self, code: str) -> str:
        """Run one authorized cell, restoring process state even on failure."""
        if hosted_tools_enabled():
            return (
                "Error: In-process Python is disabled in hosted mode. "
                "Use execute_command with a Python subprocess."
            )
        # IPython and process streams are shared by all local managers. A queued
        # call may have lost its Run by the time it reaches the interpreter.
        with _CELL_LOCK:
            require_current_dispatch()
            with chdir(self.active_directory):
                return self._execute_cell(code)

    def _execute_cell(self, code: str) -> str:
        try:
            # Keep Rich markup out of captured output and restore the parent settings.
            orig_term = os.environ.get("TERM")
            orig_no_color = os.environ.get("NO_COLOR")
            orig_rich_no_markup = os.environ.get("RICH_NO_MARKUP")

            try:
                # Disable Rich formatting
                os.environ["TERM"] = "dumb"
                os.environ["NO_COLOR"] = "1"
                os.environ["RICH_NO_MARKUP"] = "1"

                # Capture both stdout and stderr
                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    result = self.shell.run_cell(code)
            finally:
                # Restore environment
                if orig_term is not None:
                    os.environ["TERM"] = orig_term
                elif "TERM" in os.environ:
                    del os.environ["TERM"]

                if orig_no_color is not None:
                    os.environ["NO_COLOR"] = orig_no_color
                elif "NO_COLOR" in os.environ:
                    del os.environ["NO_COLOR"]

                if orig_rich_no_markup is not None:
                    os.environ["RICH_NO_MARKUP"] = orig_rich_no_markup
                elif "RICH_NO_MARKUP" in os.environ:
                    del os.environ["RICH_NO_MARKUP"]

            # Get the captured outputs
            output = out.getvalue()
            error_output = err.getvalue()

            # Combine outputs based on what's available
            if result.success:
                combined_output = []
                if output.strip():
                    combined_output.append(output.strip())
                if result.result is not None:
                    combined_output.append(str(result.result))
                if error_output.strip():  # Include stderr even on success
                    combined_output.append(f"Warnings:\n{error_output.strip()}")
                return (
                    "\n".join(combined_output)
                    if combined_output
                    else "Code executed successfully"
                )
            else:
                # Attempt to capture richer error information
                error_parts = []
                if result.error_in_exec:
                    error_parts.append(str(result.error_in_exec))
                if hasattr(result, "error_before_exec") and result.error_before_exec:
                    error_parts.append(str(result.error_before_exec))
                if error_output.strip():
                    error_parts.append(error_output.strip())

                error_msg = (
                    "\n".join(error_parts) if error_parts else "Unknown error occurred"
                )
                return f"Error: {error_msg}"
        except Exception as e:
            return f"Error executing code: {e!s}"

    def execute_shell(self, command: str) -> str:
        import platform
        import subprocess

        try:
            # Determine OS and adjust command
            if platform.system().lower() == "windows":
                shell = True
                command = f"cmd /c {command}"
            else:  # Unix-like systems
                shell = False
                command = ["bash", "-c", command]

            # Prepare environment to suppress Rich formatting
            env = build_tool_environment()
            env["TERM"] = "dumb"
            env["NO_COLOR"] = "1"
            env["RICH_NO_MARKUP"] = "1"

            # Execute command in explicit workspace directory
            result = subprocess.run(
                command,
                shell=shell,
                capture_output=True,
                text=True,
                cwd=self.active_directory,  # Force workspace context
                env=env,  # Use environment with Rich suppression
            )

            # Combine stdout and stderr if present
            output = []
            if result.stdout:
                output.append(result.stdout.strip())
            if result.stderr:
                output.append(f"Stderr:\n{result.stderr.strip()}")

            return "\n".join(output) if output else "Command executed successfully"
        except Exception as e:
            return f"Error executing shell command: {e!s}"

    async def enter_process(self, name: str) -> str:
        result = await self.process_manager.enter_process(name)
        if result:
            self.current_process = name
            return f"Entered process '{name}'"
        return f"Failed to enter process '{name}'"

    async def send_command(self, command: str) -> str:
        if not self.current_process:
            return "Not currently in any process"
        return await self.process_manager.send_command(self.current_process, command)

    async def exit_process(self) -> str:
        if not self.current_process:
            return "Not currently in any process"
        result = await self.process_manager.exit_process(self.current_process)
        self.current_process = None
        return result
