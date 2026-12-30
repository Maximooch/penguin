"""Shared, transactional child admission for every Penguin entry point."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.multi.admission import validate_spawn_request
from penguin.multi.controller import agent_tree_for, agent_trees_for
from penguin.multi.executor import AgentState, current_agent_task
from penguin.multi.outcomes import ChildExecutionOutcome
from penguin.multi.records import AgentRuntimeSpec
from penguin.multi.rollback import AdmissionSnapshot
from penguin.multi.runtime_config import model_snapshot
from penguin.security.agent_registry import agent_registry_for
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penguin.multi.executor import AgentTask

__all__ = ["AgentAdmissionService", "SpawnReceipt"]

logger = logging.getLogger(__name__)

_RUNTIME_OPTIONS = (
    "persona",
    "system_prompt",
    "model_config_id",
    "model_overrides",
    "model_output_max_tokens",
    "default_tools",
    "context_policy",
)


@dataclass
class SpawnReceipt:
    """The committed runtime, optional execution and post-commit session view."""

    spec: AgentRuntimeSpec
    background: bool
    task: AgentTask | None = None
    replayed: bool = False
    session_info: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        """Project the same child outcome for native, ActionXML and HTTP callers."""
        spec = self.spec
        session_id = self.session_info.get("id") or spec.session_id
        task = self.task
        if (
            task
            and not self.background
            and task.state.terminal
            and (task.state != AgentState.COMPLETED)
        ):
            aborted = task.state == AgentState.ABORTED
            failure = {
                "error": f"child_execution_{task.state.value}",
                "agent_id": spec.agent_id,
                "task_id": task.task_id,
                "state": task.state.value,
                "session_id": session_id,
                "details": (
                    task.error
                    if task.raw_result is not None or aborted
                    else "Child execution failed"
                ),
            }
            if aborted:
                failure["aborted"] = True
            return failure
        result = {
            "status": "ok",
            "agent_id": spec.agent_id,
            "runtime_id": spec.runtime_id,
            "root_session_id": spec.root_session_id,
            "display_name": spec.display_name,
            "parent": spec.parent_agent_id,
            "share_session": spec.options["share_session"],
            "share_context_window": spec.options["share_context_window"],
            "background": self.background,
            "session_id": session_id,
            "session_title": self.session_info.get("title"),
            "replayed": self.replayed,
        }
        if task:
            result["task_id"] = task.task_id
            result["state"] = task.state.value
            if not self.background:
                outcome = ChildExecutionOutcome.observe(task)
                result["outcome"] = outcome.to_dict()
                result["result"] = {
                    "assistant_response": outcome.summary,
                    "usage": outcome.usage,
                    "evidence_ref": outcome.evidence_ref,
                }
        return result


def _request_options(payload: Mapping[str, Any]) -> dict[str, Any]:
    options = {
        name: deepcopy(payload[name])
        for name in _RUNTIME_OPTIONS
        if payload.get(name) is not None
    }
    options.update(
        share_session=payload.get("share_session", False),
        share_context_window=payload.get("share_session", False)
        or payload.get("share_context_window", False),
        shared_context_window_max_tokens=payload.get(
            "shared_context_window_max_tokens", payload.get("shared_cw_max_tokens")
        ),
    )
    if (
        "context_policy" not in options
        and not options["share_context_window"]
        and str(options.get("persona", "")).lower() in {"audit", "auditor", "reviewer"}
    ):
        options["context_policy"] = "task"
    return options


def _session_id(core: Any, agent_id: str) -> str | None:
    conversations = getattr(
        getattr(core, "conversation_manager", None), "agent_sessions", None
    )
    if not isinstance(conversations, dict):
        return None
    session_id = getattr(
        getattr(conversations.get(agent_id), "session", None), "id", None
    )
    return session_id if isinstance(session_id, str) else None


def _effective_tools(core: Any, agent_id: str) -> tuple[str, ...] | None:
    from penguin.security.tool_capabilities import ToolCapabilityPolicy

    registry = agent_registry_for(core)
    if registry is None:
        return None
    names = registry.capabilities(
        agent_id, ToolCapabilityPolicy(None), require_registered=True
    ).allowed_names
    return tuple(sorted(names)) if names is not None else None


class AgentAdmissionService:
    """Publish one child only after its runtime, policy and initial task exist."""

    def __init__(self, core: Any) -> None:
        self.core = core
        tree = agent_tree_for(core)
        if tree is None:
            raise RuntimeError("Core unavailable for spawn_sub_agent")
        self.tree = tree

    def _create(self, agent_id: str, **kwargs: Any) -> None:
        build = getattr(type(self.core), "_build_child_runtime", None)
        if callable(build):
            build(self.core, agent_id, **kwargs)
        else:
            creator = getattr(self.core, "create_sub_agent", None)
            if not callable(creator):
                raise ValueError("Core has no create_sub_agent method")
            creator(agent_id, **kwargs)

    def admit(
        self,
        payload: Mapping[str, Any],
        *,
        default_parent: str = "default",
    ) -> SpawnReceipt:
        """Complete every mutation synchronously before notifying any observer."""
        validate_spawn_request(payload)
        agent_id = payload.get("id")
        if not agent_id:
            raise ValueError("spawn_sub_agent requires 'id'")
        context = get_current_execution_context()
        current = current_agent_task()
        if current and self.tree.executor.latest(current.agent_id) is not current:
            current = None
        actor = (current.agent_id if current else None) or getattr(
            context, "agent_id", None
        )
        parent = payload.get("parent") or actor or default_parent
        if actor and actor != "default" and parent != actor:
            raise ValueError("Child must inherit its executing parent's policy")
        validate_spawn_request({"parent": parent})
        if parent in self.tree.retiring:
            raise ValueError("Parent agent is being deleted")
        parent_spec = self.tree.runtimes.get(parent)
        if parent_spec is None and any(
            parent in tree.runtimes for tree in agent_trees_for(self.core)
        ):
            raise ValueError("Parent belongs to another session tree")
        parent_execution = (
            current.task_id
            if current
            else parent_spec.runtime_id
            if parent_spec
            else f"{self.tree.root_id}:{parent}"
        )
        request_id = (
            payload.get("request_id")
            or payload.get("_tool_call_id")
            or payload.get("tool_call_id")
            or getattr(context, "tool_call_id", None)
        )
        options = _request_options(payload)
        prompt = payload.get("initial_prompt")
        background = payload.get("background", False)
        display_name = payload.get("display_name") or agent_id
        digest = hashlib.sha256(
            json.dumps(
                [
                    agent_id,
                    display_name,
                    parent,
                    options,
                    prompt,
                    background,
                    payload.get("execution_timeout"),
                ],
                sort_keys=True,
                allow_nan=False,
            ).encode()
        ).hexdigest()
        with self.tree.reserve(
            agent_id, parent_execution, request_id, digest
        ) as previous:
            if previous is not None:
                return SpawnReceipt(
                    previous,
                    background,
                    (
                        self.tree.executor.task_by_id(previous.initial_task_id)
                        if previous.initial_task_id
                        else None
                    ),
                    replayed=True,
                )
            snapshot = AdmissionSnapshot(
                self.core, agent_id, parent, options["share_session"]
            )
            task = self.tree.executor.prepare(agent_id, prompt) if prompt else None
            spec = None
            try:
                self._create(agent_id, parent_agent_id=parent, **options)
                session_id = _session_id(self.core, agent_id)
                parent_session_id = _session_id(self.core, parent)
                registry = agent_registry_for(self.core)
                resolve = getattr(
                    type(self.core), "resolve_agent_execution_scope", None
                )
                scope = (
                    resolve(self.core, agent_id)
                    if session_id and callable(resolve)
                    else {}
                )
                windows = getattr(snapshot.manager, "agent_context_windows", None)
                window = windows.get(agent_id) if isinstance(windows, dict) else None
                limit = getattr(window, "max_context_window_tokens", None)
                spec = AgentRuntimeSpec(
                    runtime_id=uuid4().hex,
                    root_session_id=self.tree.root_id,
                    agent_id=agent_id,
                    display_name=display_name,
                    parent_agent_id=parent,
                    parent_execution_id=parent_execution,
                    session_id=session_id,
                    request_id=request_id,
                    request_digest=digest,
                    depth=parent_spec.depth + 1 if parent_spec else 1,
                    created_at=time.time(),
                    options=options,
                    model=model_snapshot(self.core, agent_id),
                    tool_policy=_effective_tools(self.core, agent_id),
                    permission_policy=(
                        registry.snapshot_permissions(agent_id)
                        if registry and registry.get(agent_id)
                        else None
                    ),
                    parent_session_id=parent_session_id,
                    context_window_limit=limit if type(limit) is int else None,
                    directory=scope.get("directory"),
                    agent_mode=scope.get("agent_mode"),
                    initial_task_id=task.task_id if task else None,
                )
                if task is not None:
                    task.execution_timeout = payload.get("execution_timeout")
                    task.metadata.update(
                        parent=parent,
                        parent_execution_id=parent_execution,
                        runtime_id=spec.runtime_id,
                        session_id=session_id,
                        share_session=options["share_session"],
                        share_context_window=options["share_context_window"],
                    )
                store = self.tree.store
                with store.transaction() if store is not None else nullcontext():
                    self.tree.publish(spec)
                    if task is not None:
                        self.tree.executor.register(task)
            except BaseException:
                if task is not None:
                    self.tree.executor.discard(task)
                try:
                    if spec is not None:
                        self.tree.forget(spec)
                finally:
                    snapshot.rollback()
                raise
            return SpawnReceipt(spec, background, task)

    async def spawn(
        self, payload: Mapping[str, Any], *, default_parent: str = "default"
    ) -> SpawnReceipt:
        """Notify observers after commit, then release the initial turn."""
        receipt = self.admit(payload, default_parent=default_parent)
        if receipt.replayed:
            return receipt
        spec = receipt.spec
        task = receipt.task
        try:
            publish = getattr(self.core, "publish_sub_agent_session_created", None)
            if callable(publish):
                info = await publish(
                    spec.agent_id,
                    parent_agent_id=spec.parent_agent_id,
                    share_session=spec.options["share_session"],
                )
                if isinstance(info, dict):
                    receipt.session_info = info
                    if task:
                        task.metadata.update(
                            session_id=info.get("id") or spec.session_id,
                            directory=info.get("directory"),
                            agent_mode=info.get("agent_mode"),
                        )
        except asyncio.CancelledError:
            if task and not receipt.background:
                await self.tree.executor.cancel(spec.agent_id)
            raise
        except Exception:
            logger.warning("Child session notification failed for %s", spec.runtime_id)
        finally:
            if task is not None:
                task.ready.set()
        if task and not receipt.background:
            try:
                await self.tree.executor.wait_for(spec.agent_id)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    await self.tree.executor.cancel(spec.agent_id)
                    raise
        return receipt
