"""Local administration over committed child records, independent of model startup."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from penguin.multi.store import AgentStore

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.multi.records import AgentRuntimeSpec

__all__ = ["AgentAdministration"]


class AgentAdministration:
    """Address one workspace and optionally one recorded root session."""

    def __init__(self, workspace: Path, root: str | None = None) -> None:
        self.store = AgentStore(workspace)
        self.root = root

    def _agent(self, agent_id: str) -> AgentRuntimeSpec:
        matches = [
            spec for spec in self.store.runtimes(self.root) if spec.agent_id == agent_id
        ]
        if len(matches) > 1:
            raise ValueError("Several roots have that child ID. Specify --root-session")
        if not matches:
            raise ValueError("Unknown child in the selected workspace and root")
        return matches[0]

    def update(self, action: str, identifier: str) -> dict[str, Any]:
        """Use an exact runtime generation for edits and an exact ID for cancel."""
        self.store.settle_interrupted(self.root)
        if action == "cancel":
            tasks = self.store.tasks(self.root, task_id=identifier)
            if not tasks:
                raise ValueError("Unknown task in the selected workspace and root")
            task = tasks[0]
            requested = self.store.request_cancel(task.root_session_id, task.task_id)
            if not requested:
                task = self.store.tasks(task.root_session_id, task_id=task.task_id)[0]
            return {
                "agent_id": task.agent_id,
                "runtime_id": task.runtime_id,
                "task_id": task.task_id,
                "state": task.state,
                "status": "cancel_requested" if requested else "already_settled",
            }
        spec = self._agent(identifier)
        if action == "delete":
            self.store.archive(spec)
            status = "deleted"
        elif action in {"pause", "resume"}:
            self.store.set_paused(spec.runtime_id, action == "pause")
            status = "paused" if action == "pause" else "resumed"
        else:
            raise ValueError("Unknown child control operation")
        return {
            "agent_id": spec.agent_id,
            "runtime_id": spec.runtime_id,
            "root_session_id": spec.root_session_id,
            "status": status,
        }

    def tasks(self, agent_id: str | None = None) -> dict[str, Any]:
        """Bounded history summaries exclude prompts and full provider responses."""
        self.store.settle_interrupted(self.root)
        records = self.store.tasks(self.root, agent_id=agent_id)
        return {
            "tasks": [
                {
                    "task_id": record.task_id,
                    "agent_id": record.agent_id,
                    "root_session_id": record.root_session_id,
                    "runtime_id": record.runtime_id,
                    **(
                        {"environment_id": record.environment_id}
                        if record.environment_id
                        else {}
                    ),
                    "parent_task_id": record.parent_task_id,
                    "restarts_task_id": record.restarts_task_id,
                    "state": record.state,
                    "created_at": record.created_at,
                    "started_at": record.started_at,
                    "ended_at": record.ended_at,
                    "outcome": record.outcome.to_dict(public=True),
                }
                for record in records
            ],
            "stats": dict(Counter(record.state for record in records)),
        }

    def roster(self) -> list[dict[str, Any]]:
        """List each committed child and its recorded primary parent per root."""
        if not self.store.path.exists():
            return []
        self.store.settle_interrupted(self.root)
        rows = {}
        with self.store.transaction() as db:
            db.execute("BEGIN")
            specs = self.store.runtimes(self.root)
            latest = {
                record.runtime_id: record for record in self.store.tasks(self.root)
            }
            for spec in specs:
                root = spec.root_session_id
                owner = rows.setdefault(
                    (root, spec.parent_agent_id),
                    {
                        "id": spec.parent_agent_id,
                        "root_session_id": root,
                        "session_id": spec.parent_session_id,
                        "is_sub_agent": False,
                        "parent": None,
                        "children": [],
                    },
                )
                owner["children"].append(spec.agent_id)
                task = latest.get(spec.runtime_id)
                row = rows.setdefault((root, spec.agent_id), {"children": []})
                row.update(
                    id=spec.agent_id,
                    display_name=spec.display_name,
                    is_sub_agent=True,
                    root_session_id=root,
                    runtime_id=spec.runtime_id,
                    parent=spec.parent_agent_id,
                    session_id=spec.session_id,
                    persona=spec.options.get("persona"),
                    model={
                        "model": spec.model.get("model"),
                        "provider": spec.model.get("provider"),
                    },
                    default_tools=spec.tool_policy,
                    share_session=spec.options["share_session"],
                    share_context_window=spec.options["share_context_window"],
                    task_id=task.task_id if task else None,
                    state=task.state if task else "idle",
                    paused=self.store.paused(spec.runtime_id),
                )
                if spec.environment_id:
                    row["environment_id"] = spec.environment_id
        return list(rows.values())

    def tree(self) -> dict[str, Any]:
        """Preserve the single-tree shape and keep same-named roots disjoint."""
        roots = {}
        for row in self.roster():
            entry = roots.setdefault(
                row["root_session_id"],
                {"agents": {}, "hierarchy": {}, "context_sharing": {}},
            )
            agent_id = row["id"]
            entry["agents"][agent_id] = row
            if row["children"]:
                entry["hierarchy"][agent_id] = row["children"]
            entry["context_sharing"][agent_id] = {
                "share_session": row.get("share_session", False),
                "share_context_window": row.get("share_context_window", False),
            }
        if len(roots) == 1:
            return next(iter(roots.values()))
        return {"roots": roots}
