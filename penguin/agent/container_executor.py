"""One-shot Docker execution with a host-owned model boundary and cleanup."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from penguin.system.execution_context import get_current_execution_context
from penguin.utils.errors import PenguinError

from .container_runner import MAX_FRAME

__all__ = ["ContainerExecutor"]

logger = logging.getLogger(__name__)

_BOOT = """
import contextlib, sys
with contextlib.redirect_stdout(sys.stderr):
    from penguin.agent.container_runner import main
raise SystemExit(main())
"""


def _encode(payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, allow_nan=False).encode() + b"\n"
    if len(data) > MAX_FRAME:
        raise PenguinError("Container frame exceeds the worker limit")
    return data


async def _read(stream: asyncio.StreamReader) -> dict[str, Any]:
    data = await stream.readline()
    if not data.endswith(b"\n") or len(data) > MAX_FRAME:
        raise PenguinError("Container did not return a complete frame")
    result = json.loads(data)
    if not isinstance(result, dict):
        raise PenguinError("Invalid worker frame")
    return result


def _limit(value: Any, default: float) -> float:
    if value is None:
        return default
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise PenguinError("Invalid container resource limit")
    return min(value, default)


def _docker_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "TEMP",
            "TMP",
            "LANG",
        }
    }


class ContainerExecutor:
    """Run a trusted installed worker. Agent input never authorizes mounts."""

    def __init__(
        self,
        image_name: str = "penguin-agent:latest",
        workspace_mount: str | None = None,
        *,
        writable: bool = False,
        worker: str = "basic",
        api_client: Any | None = None,
    ) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", image_name):
            raise ValueError("Invalid container image")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", worker):
            raise ValueError("Invalid container worker")
        if writable and not workspace_mount:
            raise ValueError("Writable workers require a selected checkout")
        self.image_name = image_name
        self.workspace_mount = workspace_mount
        self.writable = writable
        self.worker = worker
        self.api_client = api_client

    def _mount(self) -> list[str]:
        if not self.workspace_mount:
            return []
        context = get_current_execution_context()
        supplied = Path(self.workspace_mount)
        root = supplied.resolve(strict=True)
        if (
            not supplied.is_absolute()
            or supplied.is_symlink()
            or not root.is_dir()
            or root == Path(root.anchor)
            or root == Path.home().resolve()
            or any(char in str(root) for char in ',\n\r"')
            or context is None
            or not context.project_root
            or root != Path(context.project_root).resolve()
            or not context.allowed_roots
            or not any(root == Path(path).resolve() for path in context.allowed_roots)
        ):
            raise PenguinError("Container checkout is outside its execution scope")
        mode = "" if self.writable else ",readonly"
        return [
            "--mount",
            f"type=bind,src={root},dst=/workspace,bind-recursive=disabled{mode}",
        ]

    def _command(self, config: dict[str, Any], cid: Path) -> list[str]:
        security = config.get("security") or {}
        if self.writable:
            context = get_current_execution_context()
            if (
                context is None
                or not context.session_id
                or not context.request_id
                or not context.agent_id
                or context.agent_id != config.get("name")
            ):
                raise PenguinError("Writable workers require the active agent scope")
        if security.get("sandbox_type", "docker") not in {"docker", "shared_docker"}:
            raise PenguinError("This executor requires a Docker sandbox")
        if (
            config.get("mounts")
            or config.get("env")
            or security.get("allowed_outbound_domains")
        ):
            raise PenguinError(
                "Agent-supplied mounts, environment and network are disabled"
            )
        if self.worker == "basic" and (
            self.api_client is None
            or config.get("tools")
            or security.get("allowed_tools")
            or config.get("type")
            not in (None, "penguin.agent.basic_agent.BasicPenguinAgent")
            or (
                config.get("model_id")
                and config["model_id"]
                != getattr(
                    getattr(self.api_client, "model_config", None), "model", None
                )
            )
        ):
            raise PenguinError("The basic worker requires the selected text-only model")
        limits = config.get("limits") or {}
        memory = int(_limit(limits.get("max_memory_mb"), 512))
        cpu = _limit(limits.get("max_cpu_pct"), 100) / 100
        if memory < 6 or cpu < 0.01:
            raise PenguinError("Resource limit is too small for Docker")
        return [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--interactive",
            "--cidfile",
            str(cid),
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=128m",
            "--env",
            "HOME=/tmp",
            "--env",
            "PENGUIN_WORKSPACE=/tmp/penguin",
            "--env",
            "PENGUIN_TOOL_ENVIRONMENT=hosted",
            "--memory",
            f"{memory}m",
            "--cpus",
            str(cpu),
            "--user",
            "10001:10001",
            *self._mount(),
            "--entrypoint",
            "python",
            self.image_name,
            "-I",
            "-c",
            _BOOT,
        ]

    async def _infer(self, config: dict[str, Any], prompt: str) -> str:
        client = copy.copy(self.api_client)
        client.set_system_prompt(
            config.get("system_prompt") or "Answer using plain text."
        )
        result = await client.get_response_result(
            messages=[{"role": "user", "content": prompt}],
            stream=False,
            tools=[],
            max_output_tokens=int(
                _limit((config.get("limits") or {}).get("max_tokens"), 4096)
            ),
        )
        if (
            not result.succeeded
            or result.error
            or not result.text
            or getattr(result, "tool_calls", None)
            or result.pending_tool_call
        ):
            raise PenguinError("Container inference did not return a text response")
        return result.text

    async def _exchange(
        self,
        process: asyncio.subprocess.Process,
        config: dict[str, Any],
        prompt: str,
        request: bytes,
    ) -> dict[str, Any]:
        reader, writer = process.stdout, process.stdin
        if reader is None or writer is None:
            raise PenguinError("Docker pipe unavailable")
        writer.write(request)
        await writer.drain()
        if self.worker == "basic":
            if await _read(reader) != {"op": "infer"}:
                raise PenguinError("Unexpected worker request")
            answer = await self._infer(config, prompt)
            writer.write(_encode({"text": answer}))
            await writer.drain()
        writer.close()
        response = await _read(reader)
        if (
            await reader.read(1)
            or await process.wait() != 0
            or response.get("op") != "result"
        ):
            raise PenguinError("Container execution failed")
        result = response.get("result")
        if not isinstance(result, dict) or result.get("status") != "completed":
            raise PenguinError("Worker reported a failure")
        if self.worker == "basic" and (
            result.get("assistant_response") != answer
            or result.get("action_results") != []
        ):
            raise PenguinError("Unexpected basic worker output")
        return result

    @staticmethod
    async def _cleanup(process: asyncio.subprocess.Process, cid: Path) -> None:
        """Terminate the CLI and remove only a verified ID issued for this run."""
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            try:
                async with asyncio.timeout(5):
                    if process.stdout:
                        while await process.stdout.read(65536):
                            pass
                    await process.wait()
            except TimeoutError:
                logger.warning("Timed out draining the Docker client")
        if not cid.is_file() or cid.is_symlink() or cid.stat().st_size > 66:
            return
        identifier = cid.read_text(encoding="ascii").strip()
        if not re.fullmatch("[0-9a-f]{64}", identifier):
            raise PenguinError("Docker returned an invalid container ID")
        # --rm handles ordinary exits. A killed client may have left the worker alive.
        if process.returncode == 0:
            return
        removal = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "--force",
            identifier,
            env=_docker_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            if await asyncio.wait_for(removal.wait(), 10):
                logger.warning("Docker did not confirm removal of the one-shot worker")
        finally:
            if removal.returncode is None:
                removal.kill()
                await removal.wait()

    async def execute_agent(
        self,
        agent_config: dict[str, Any],
        prompt: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute one bounded request. Never silently run an isolated agent locally."""
        try:
            if not isinstance(prompt, str) or not prompt.strip():
                raise PenguinError("A nonempty prompt is required")
            request = _encode(
                {
                    "version": 1,
                    "worker": self.worker,
                    "prompt": prompt,
                    "context": {
                        k: v
                        for k, v in (context or {}).items()
                        if k in {"task_id", "project_id"} and isinstance(v, str)
                    },
                }
            )
            timeout = _limit(
                (agent_config.get("limits") or {}).get("max_wall_clock_sec"), 300
            )
            with tempfile.TemporaryDirectory(prefix="penguin-container-") as tmp:
                cid = Path(tmp) / "worker.cid"
                args = self._command(agent_config, cid)
                launch = asyncio.create_task(
                    asyncio.create_subprocess_exec(
                        *args,
                        env=_docker_env(),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        limit=MAX_FRAME,
                    )
                )
                process = None
                try:
                    async with asyncio.timeout(timeout):
                        process = await asyncio.shield(launch)
                        return await self._exchange(
                            process, agent_config, prompt, request
                        )
                finally:
                    if process is None and not launch.cancelled():
                        process = await asyncio.shield(launch)
                    if process is not None:
                        await asyncio.shield(self._cleanup(process, cid))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Container execution failed (%s)", type(exc).__name__)
            return {
                "status": "error",
                "error": "Container execution unavailable or incomplete",
                "fallback_used": False,
            }
