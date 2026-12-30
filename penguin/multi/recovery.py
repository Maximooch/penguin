"""Rehydrate a committed root without manufacturing conversations or replaying work."""

from __future__ import annotations

from typing import TYPE_CHECKING

from penguin.multi.admission import validate_spawn_request
from penguin.multi.disposal import release_runtime
from penguin.multi.environments import validate_checkout, validate_session
from penguin.multi.rollback import AdmissionSnapshot

if TYPE_CHECKING:
    from penguin.multi.controller import AgentTreeController
    from penguin.multi.records import AgentRuntimeSpec

__all__ = ["restore_agent_tree"]


def _validate(tree: AgentTreeController, spec: AgentRuntimeSpec) -> None:
    """Reject invalid ownership before constructing a provider or touching files."""
    validate_spawn_request({"id": spec.agent_id, "parent": spec.parent_agent_id})
    if not spec.session_id or not spec.model or spec.permission_policy is None:
        raise ValueError("Saved child runtime is incomplete")
    validate_checkout(tree.core, spec)
    parent = tree.runtimes.get(spec.parent_agent_id)
    if (
        spec.root_session_id != tree.root_id
        or spec.depth != (parent.depth + 1 if parent else 1)
        or (parent is not None and parent.session_id != spec.parent_session_id)
    ):
        raise ValueError("Invalid saved child relationship")
    validate_spawn_request(spec.options)
    # Reuse all the fresh-ID and path-redirect checks. Do not run admission
    # rollback here, as its fresh-session cleanup would erase existing data.
    AdmissionSnapshot(
        tree.core, spec.agent_id, spec.parent_agent_id, spec.options["share_session"]
    )


def restore_agent_tree(tree: AgentTreeController) -> None:
    """Load one trusted root parent-first while its registry lock is held."""
    store = tree.store
    if not store or not tree.root_session_id:
        return
    specs = store.runtimes(tree.root_id)
    if not specs:
        return
    build = getattr(type(tree.core), "_build_child_runtime", None)
    if not callable(build):
        raise ValueError("This core does not support child runtime recovery")
    store.settle_interrupted(tree.root_id)
    latest = {}
    for record in store.tasks(tree.root_id):
        if not record.outcome.terminal_outcome:
            raise ValueError("A live or unconfirmed worker still owns this agent tree")
        latest[record.runtime_id] = record
    attached = []
    try:
        for spec in sorted(specs, key=lambda item: item.depth):
            if spec.single_turn:
                # No nonterminal owners remain. Preserve attempt history but do
                # not reopen this isolated session or make it restartable.
                store.archive(spec)
                continue
            with tree.reserve(
                spec.agent_id,
                spec.parent_execution_id,
                spec.request_id,
                spec.request_digest,
            ) as previous:
                if previous is not None:
                    raise ValueError("Duplicate saved child admission")
                _validate(tree, spec)
                record = latest.get(spec.runtime_id)
                if record is not None and (
                    record.agent_id != spec.agent_id
                    or record.session_id != spec.session_id
                    or record.environment_id != spec.environment_id
                ):
                    raise ValueError("Saved attempt does not belong to this child")
                build(
                    tree.core,
                    spec.agent_id,
                    parent_agent_id=spec.parent_agent_id,
                    _restore_runtime=spec,
                    **spec.options,
                )
                tree.attach_runtime(spec)
                attached.append(spec)
                validate_session(tree.core, spec)
                if record:
                    tree.executor.restore_latest(record)
    except BaseException:
        for spec in reversed(attached):
            release_runtime(tree, spec)
        raise
