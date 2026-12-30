"""Pause tool dispatch for a user reply without returning ASK to the model."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from penguin.security.approval import ApprovalStatus, get_approval_manager
from penguin.security.approval_owner import approval_owner
from penguin.security.tool_permissions import (
    extract_resources_from_input,
    get_highest_risk_operation,
    get_tool_operations,
)
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.integrations.mcp.approval import MCPApproval
    from penguin.system.execution_context import ExecutionContext
    from penguin.tools.tool_manager import ToolManager

APPROVAL_WAIT_SECONDS = 300.0
_APPROVAL_POLL_SECONDS = 0.05


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    """Private snapshot of the canonical call submitted for permission checks."""

    requested_name: str
    name: str
    arguments: dict[str, Any]
    context: dict[str, Any]
    paths: frozenset[Path]
    client: Any = None
    mcp: Any = None
    mcp_approval: MCPApproval | None = None
    principal: str | None = field(
        default_factory=approval_owner, init=False, repr=False
    )
    execution: ExecutionContext | None = field(
        default_factory=lambda: copy.deepcopy(get_current_execution_context()),
        init=False,
        repr=False,
    )

    def denied(self, reason: str) -> str:
        """Return a consistent denial without echoing tool arguments."""
        return json.dumps(
            {"error": "permission_denied", "tool": self.name, "reason": reason}
        )


@dataclass(slots=True)
class _PathScope:
    paths: frozenset[Path]
    active: bool = True


_authorized_paths: ContextVar[_PathScope | None] = ContextVar(
    "authorized_tool_paths", default=None
)


def filesystem_targets(
    name: str, arguments: dict[str, Any], context: dict[str, Any]
) -> frozenset[Path]:
    """Resolve only filesystem resources, including every file in a patch."""
    if not any(op.category == "filesystem" for op in get_tool_operations(name)):
        return frozenset()
    resources = extract_resources_from_input(name, arguments, context)
    return frozenset(Path(resource).expanduser().resolve() for resource in resources)


@dataclass(slots=True)
class ToolGrant:
    """One permission decision, bound to one owner and one prepared call.

    Dispatch consumes the captured value itself. There is no grant lookup by
    argument equality, and no field a tool can supply to bypass authorization.
    """

    owner: ToolManager = field(repr=False)
    call: PreparedToolCall = field(repr=False)
    resumed: bool = False
    _used: bool = field(default=False, init=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    @contextmanager
    def consume(self, owner: ToolManager) -> Iterator[PreparedToolCall | str]:
        """Spend the grant, refusing changed paths or a newly imposed denial."""
        if owner is not self.owner:
            raise PermissionError("Tool grant belongs to another manager")
        with self._lock:
            if self._used:
                raise PermissionError("Tool grant already consumed")
            self._used = True

        call = self.call
        if call.mcp is not None and owner._get_mcp_provider() is not call.mcp:
            yield call.denied("MCP provider changed before dispatch.")
            return
        if (
            call.principal != approval_owner()
            or call.execution != get_current_execution_context()
        ):
            yield call.denied("Tool caller changed before dispatch.")
            return
        agent_id = call.context.get("agent_id") or "default"
        if owner.agent_policies.revision(agent_id) != call.context.get(
            "agent_policy_revision"
        ):
            yield call.denied("Agent policy changed before dispatch.")
            return
        if call.context.get("_session_access_override"):
            from penguin.security.session_access import get_session_access

            session_id = call.context.get("session_id") or call.context.get(
                "conversation_id"
            )
            if not session_id or get_session_access(session_id) != "full_access":
                yield call.denied("Session access was revoked before dispatch.")
                return
        if call.name in {"execute_command", "process_start"}:
            cwd = Path(call.arguments["cwd"])
            try:
                unchanged = cwd.resolve() == cwd
            except (ValueError, OSError, RuntimeError):
                unchanged = False
            if not unchanged:
                yield call.denied("The working directory changed after authorization.")
                return
        if call.paths:
            try:
                current = filesystem_targets(call.name, call.arguments, call.context)
            except (ValueError, OSError, RuntimeError):
                current = None
            if current != call.paths:
                yield call.denied("A filesystem target changed after authorization.")
                return
        if self.resumed:
            # A policy can become stricter during the human wait. Re-evaluate
            # hard denials only. Never create another prompt for this call.
            from penguin.security.permission_engine import PermissionResult

            result, reason = owner.check_tool_permission(
                call.name, call.arguments, call.context
            )
            if owner._permission_enabled and result not in (
                PermissionResult.ALLOW,
                PermissionResult.ASK,
            ):
                yield call.denied(reason or "Permission service returned no decision.")
                return

        scope = _PathScope(call.paths)
        token = _authorized_paths.set(scope)
        try:
            yield call
        finally:
            # Child tasks inherit ContextVars. Revoke their copy on return too.
            scope.active = False
            _authorized_paths.reset(token)


def normalize_process_launch(arguments: dict[str, Any], root: str) -> dict[str, Any]:
    """Bind approval and launch to the same absolute working directory."""
    cwd = Path(arguments.get("cwd") or root).expanduser()
    if not cwd.is_absolute():
        cwd = Path(root) / cwd
    return {**arguments, "cwd": str(cwd.resolve())}


def is_path_authorized(path: Path) -> bool:
    """Allow only the exact resolved targets of the current live dispatch."""
    scope = _authorized_paths.get()
    return bool(scope and scope.active and path.expanduser().resolve() in scope.paths)


def approval_identity(
    tool: str, arguments: dict[str, Any], context: dict[str, Any]
) -> tuple[str, str, list[str]]:
    """Describe the operation and every target covered by an approval."""
    if tool.startswith("mcp__") and context.get("_mcp_resource"):
        target = context["_mcp_resource"]
        return "network.post", target, [target]
    operation = get_highest_risk_operation(tool)
    resources = extract_resources_from_input(tool, arguments, context)
    if any(op.category == "filesystem" for op in get_tool_operations(tool)):
        # Bind both the prompt and its grant to the target at approval time.
        # Dispatch must not follow a symlink retargeted after that decision.
        resources = [
            str(Path(resource).expanduser().resolve()) for resource in resources
        ]
    # Unknown tools have no resource extractor: bind approval to their arguments.
    resource = (
        resources[0]
        if len(resources) == 1
        else json.dumps(resources or arguments, sort_keys=True)
    )
    return operation.value if operation else f"tool.{tool}", resource, resources


async def wait_for_tool_approval(response: str | dict[str, Any]) -> bool:
    """Wait for approval, expiring or rejecting the request on cancellation."""
    payload = json.loads(response) if isinstance(response, str) else response
    manager = get_approval_manager()
    request_id = payload["approval_id"]
    deadline = asyncio.get_running_loop().time() + APPROVAL_WAIT_SECONDS
    try:
        while True:
            request = manager.get_request(request_id)
            if request is None:
                return False
            if request.status != ApprovalStatus.PENDING:
                return request.status == ApprovalStatus.APPROVED
            remaining = deadline - asyncio.get_running_loop().time()
            if request.is_expired() or remaining <= 0:
                manager.expire(request_id)
                return False
            await asyncio.sleep(min(_APPROVAL_POLL_SECONDS, remaining))
    except asyncio.CancelledError:
        manager.deny(request_id)
        raise


__all__ = [
    "PreparedToolCall",
    "ToolGrant",
    "approval_identity",
    "filesystem_targets",
    "is_path_authorized",
    "normalize_process_launch",
    "wait_for_tool_approval",
]
