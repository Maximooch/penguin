"""Bounded, connection-owned terminal handles for explicitly opted-in clients."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.tools.process_tools import process_owner

if TYPE_CHECKING:
    from .client_terminals import ClientTerminals

__all__ = ["ClientTerminalPool", "TerminalRun"]

_MAX_LIVE = 32
_MAX_PER_ROOT = 4
_MAX_COMPLETED = 64
_MAX_CHARS = 65_536


@dataclass
class TerminalRun:
    """The opaque process handle is distinct from the editor's terminal ID."""

    root: str
    owner: tuple[str, str]
    connection: Any
    session: Any
    request_id: str | None
    fingerprint: bytes
    handle: str = field(default_factory=lambda: "client_" + uuid4().hex)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    terminal_id: str | None = None
    result: dict[str, Any] | None = None
    cleanup_errors: list[str] = field(default_factory=list)
    stopping: bool = False

    def settled(self, task: asyncio.Task[None]) -> None:
        """Unblock callers even if shutdown preempted the first coroutine step."""
        if task.cancelled() and self.result is None:
            self.result = {"status": "error", "error": "client_terminal_stopped"}
            self.ready.set()

    def stop(self) -> None:
        """A second stop must never interrupt the first stop's cleanup."""
        if self.result is None and not self.stopping and self.task is not None:
            self.stopping = True
            self.task.cancel()

    def snapshot(self, *, limit: int | None = None) -> dict[str, Any]:
        """Expose a bounded snapshot without consuming the editor's cursor."""
        payload = dict(self.result or {"status": "running"})
        text = payload.pop("output", "")
        if limit is not None:
            payload["output"] = text[-limit:] if limit else ""
            payload["truncated"] = bool(payload.get("truncated") or len(text) > limit)
        if self.cleanup_errors:
            payload["cleanup_errors"] = list(self.cleanup_errors)
        process_status = "running"
        if self.result is not None:
            # A kill request is not exit evidence. A lost connection or a
            # timeout must not make a process look definitively stopped.
            payload.setdefault("status", "error")
            observed = payload.get("returncode") is not None or bool(
                payload.get("signal")
            )
            process_status = "exited" if observed else "unknown"
        return {
            **payload,
            "execution_host": "client",
            "process_id": self.handle,
            "process_status": process_status,
        }


class ClientTerminalPool:
    """Own terminal cleanup across turns. Never transfer authority on reconnect."""

    def __init__(self) -> None:
        self._handles: dict[str, TerminalRun] = {}

    def active(self, root: str) -> bool:
        return any(
            item.root == root and item.result is None for item in self._handles.values()
        )

    def _prune(self) -> None:
        finished = [
            key for key, item in self._handles.items() if item.result is not None
        ]
        for key in finished[:-_MAX_COMPLETED]:
            self._handles.pop(key, None)

    async def _drive(
        self,
        run: TerminalRun,
        client: ClientTerminals,
        args: dict[str, Any],
        context: dict[str, Any],
    ) -> None:
        try:
            result = await client.foreground(args, context, run=run)
            run.result = json.loads(result)
        except asyncio.CancelledError:
            run.result = {"status": "error", "error": "client_terminal_stopped"}
        except Exception:
            run.result = {"status": "error", "error": "client_terminal_failed"}
        finally:
            run.ready.set()
            self._prune()

    async def execute(
        self,
        client: ClientTerminals,
        name: str,
        args: dict[str, Any],
        context: dict[str, Any],
    ) -> str:
        """Handle one already-authorized command or management call."""
        owner = process_owner(context)
        if owner[0] != client.root:
            return json.dumps({"error": "unknown_process_id"})
        if name in {"execute_command", "process_start"}:
            return json.dumps(await self._launch(client, owner, name, args, context))
        handle = args.get("process_id")
        run = self._handles.get(handle) if isinstance(handle, str) else None
        if (
            run is None
            or run.owner != owner
            or run.connection is not client.connection
            or run.session is not client.session
        ):
            return json.dumps({"error": "unknown_process_id"})
        if name == "process_status":
            return json.dumps(run.snapshot())
        if name == "process_stop":
            if args.get("mode", "kill") != "kill" or "timeout" in args:
                return json.dumps({"error": "client_terminal_supports_kill_only"})
            run.stop()
            await self._drain([run])
            return json.dumps(run.snapshot(limit=12_000))
        if name != "process_poll":
            return json.dumps({"error": "unsupported_client_terminal_operation"})
        limit = args.get("max_chars", 12_000)
        wait = args.get("wait_ms", 5000)
        if (
            type(limit) is not int
            or not 0 <= limit <= _MAX_CHARS
            or type(wait) is not int
            or not 0 <= wait <= 60_000
            or "since_sequence" in args
        ):
            return json.dumps({"error": "invalid_client_terminal_poll"})
        return json.dumps(await self._poll(run, wait, limit))

    async def _launch(
        self,
        client: ClientTerminals,
        owner: tuple[str, str],
        name: str,
        args: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        wait = args.get("yield_time_ms", 0 if name == "process_start" else 3000)
        limit = args.get("max_chars", 12_000)
        if (
            type(wait) is not int
            or not 0 <= wait <= 60_000
            or type(limit) is not int
            or not 0 <= limit <= _MAX_CHARS
            or args.get("stdin", False) is not False
            or args.get("expected_long_running")
            or "timeout" in args
        ):
            return {"error": "invalid_client_terminal_launch"}
        request_id = context.get("tool_call_id")
        fingerprint = b""
        if request_id:
            if not isinstance(request_id, str) or len(request_id) > 512:
                return {"error": "invalid_client_terminal_request"}
            try:
                data = json.dumps(
                    [name, client.shell, args], sort_keys=True, allow_nan=False
                )
            except (TypeError, ValueError):
                return {"error": "invalid_client_terminal_launch"}
            fingerprint = hashlib.sha256(data.encode()).digest()
            for previous in self._handles.values():
                if (
                    previous.request_id == request_id
                    and previous.owner == owner
                    and previous.connection is client.connection
                    and previous.session is client.session
                ):
                    if previous.fingerprint != fingerprint:
                        return {"error": "client_terminal_request_conflict"}
                    await previous.ready.wait()
                    if previous.result is not None and previous.terminal_id is None:
                        return previous.result
                    return previous.snapshot(limit=limit)
        live = [item for item in self._handles.values() if item.result is None]
        if (
            len(live) >= _MAX_LIVE
            or sum(t.root == client.root for t in live) >= _MAX_PER_ROOT
        ):
            return {"error": "client_terminal_capacity"}
        run = TerminalRun(
            client.root,
            owner,
            client.connection,
            client.session,
            request_id,
            fingerprint,
        )
        self._handles[run.handle] = run
        launch = {**args, "max_chars": _MAX_CHARS}
        launch.pop("yield_time_ms", None)
        run.task = asyncio.create_task(
            self._drive(run, client, launch, context), name="acp-" + run.handle
        )
        run.task.add_done_callback(run.settled)
        try:
            await run.ready.wait()
            if run.result is not None and run.terminal_id is None:
                return run.result
            return (
                await self._poll(run, wait, limit)
                if wait
                else run.snapshot(limit=limit)
            )
        except asyncio.CancelledError:
            # The caller has not yet received a handle it could stop.
            run.stop()
            await self._drain([run])
            self._handles.pop(run.handle, None)
            raise

    async def _poll(self, run: TerminalRun, wait: int, limit: int) -> dict[str, Any]:
        if run.task is not None and run.result is None and wait:
            await asyncio.wait([run.task], timeout=wait / 1000)
        if run.result is not None or not limit or run.terminal_id is None:
            return run.snapshot(limit=limit)
        try:
            output = await asyncio.wait_for(
                run.connection.terminal_output(
                    session_id=run.root, terminal_id=run.terminal_id
                ),
                5,
            )
            if run.result is not None:
                return run.snapshot(limit=limit)
            return {
                **run.snapshot(),
                "output": output.output[-limit:],
                "truncated": output.truncated or len(output.output) > limit,
            }
        except Exception:
            if run.result is not None:
                return run.snapshot(limit=limit)
            return {**run.snapshot(), "error": "client_terminal_output_unavailable"}

    async def _drain(self, runs: list[TerminalRun]) -> None:
        tasks = [item.task for item in runs if item.task is not None]
        await asyncio.gather(
            *(asyncio.shield(task) for task in tasks), return_exceptions=True
        )
        for run in runs:
            if run.result is None:
                run.result = {"status": "error", "error": "client_terminal_stopped"}
                run.ready.set()

    def cancel_all(self) -> None:
        """Signal shutdown for synchronous callers. Async owners also join."""
        for run in self._handles.values():
            run.stop()

    async def close(self, root: str | None = None) -> None:
        """Stop the selected owner's live handles and forget completed output."""
        runs = [
            run for run in self._handles.values() if root is None or run.root == root
        ]
        for run in runs:
            run.stop()
        await self._drain(runs)
        for run in runs:
            self._handles.pop(run.handle, None)
