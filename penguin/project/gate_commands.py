"""Run declared workflow checks through Penguin's normal permission boundary."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import uuid
from typing import TYPE_CHECKING, Any, Protocol

from .exceptions import ValidationError

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["CheckTools", "command_line", "run_check", "run_recipe"]

logger = logging.getLogger(__name__)


class CheckTools(Protocol):
    """The worker-owned command dispatcher. Never taken from a blueprint."""

    async def execute_tool_async(
        self, tool_name: str, tool_input: dict[str, Any], context: dict[str, Any]
    ) -> str | dict[str, Any]: ...


def command_line(argv: list[str]) -> str:
    """Quote fixed pytest arguments for the platform's process runtime."""
    if os.name != "nt":
        return shlex.join(argv)
    # cmd.exe expands environment references even inside double quotes.
    if any(any(c in part for c in '"%!\r\n\x00') for part in argv):
        raise ValidationError("Unsafe Windows command argument")
    return " ".join(f'"{part}"' for part in argv)


async def run_check(
    tools: CheckTools,
    workspace: Path,
    command: str,
    *,
    timeout: float,
) -> int:
    """Wait for a real exit code, including across deferred output polls."""
    context = {"directory": str(workspace.resolve())}
    request: dict[str, Any] = {
        "command": command,
        "timeout_seconds": timeout,
        "yield_time_ms": 1000,
        "max_chars": 4096,
    }
    process_id = None
    try:
        async with asyncio.timeout(timeout):
            while True:
                result = await tools.execute_tool_async(
                    "process_poll" if process_id else "execute_command",
                    request,
                    {**context, "tool_call_id": f"check-{uuid.uuid4().hex}"},
                )
                if not isinstance(result, dict):
                    raise ValidationError(
                        "Command was denied or returned no exit evidence"
                    )
                if result.get("process_status") == "exited":
                    process_id = None
                    code = result.get("returncode")
                    if type(code) is not int or (
                        code == 0 and result.get("status") != "completed"
                    ):
                        raise ValidationError("Command exited without a valid result")
                    return code
                if (
                    result.get("process_status") != "running"
                    or result.get("status") != "completed"
                    or not isinstance(result.get("process_id"), str)
                    or not result["process_id"]
                    or (process_id and result["process_id"] != process_id)
                ):
                    raise ValidationError("Command failed or was not approved")
                process_id = result["process_id"]
                request = {"process_id": process_id, "wait_ms": 1000, "max_chars": 4096}
    finally:
        if process_id:
            try:
                async with asyncio.timeout(5):
                    await tools.execute_tool_async(
                        "process_stop", {"process_id": process_id}, context
                    )
            except (TimeoutError, OSError, RuntimeError):
                logger.warning("Could not stop the workflow check", exc_info=True)


async def run_recipe(
    recipe: dict[str, Any], tools: CheckTools | None, workspace: Path
) -> dict[str, Any]:
    """Validate the full recipe before dispatch. Store only compact exit evidence."""
    if not isinstance(recipe, dict) or not isinstance(recipe.get("steps"), list):
        raise ValidationError("Missing usage recipe or steps", field="recipe")
    if not recipe["steps"]:
        raise ValidationError("No executable steps in usage recipe", field="recipe")
    for step in recipe["steps"]:
        if (
            not isinstance(step, dict)
            or set(step) != {"shell"}
            or not isinstance(step["shell"], str)
            or not step["shell"].strip()
        ):
            raise ValidationError("Unsupported recipe step", field="recipe_step")
    if tools is None:
        raise ValidationError("Usage checks require a permission-aware tool manager")

    steps: list[dict[str, Any]] = []
    for index, step in enumerate(recipe["steps"], 1):
        code = await run_check(tools, workspace, step["shell"], timeout=120)
        steps.append({"index": index, "type": "shell", "returncode": code})
        if code:
            break
    return {
        "success": all(item["returncode"] == 0 for item in steps),
        "recipe": recipe.get("name", "unnamed"),
        "steps": steps,
    }
