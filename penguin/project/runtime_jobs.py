"""Runtime job records for project-scoped execution attempts."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

RUNTIME_JOB_RESULT_JSON_LIMIT = 64 * 1024
RUNTIME_JOB_RESULT_SUMMARY_LIMIT = 4 * 1024
RUNTIME_JOB_ERROR_LIMIT = 16 * 1024

TERMINAL_RUNTIME_JOB_STATUSES = frozenset(
    {
        "completed",
        "succeeded",
        "failed",
        "cancelled",
        "stale",
        "timed_out",
        "skipped",
        "pending_review",
    }
)


@dataclass
class RuntimeJobRecord:
    """Durable runtime job record stored with project/task state."""

    job_id: str
    kind: str
    status: str
    started_at: str
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    project_id: str | None = None
    task_id: str | None = None
    session_id: str | None = None
    finished_at: str | None = None
    cancel_requested: bool = False
    cancel_reason: str | None = None
    result_summary: str | None = None
    result_json: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    parent_run_id: str | None = None
    attempt_number: int = 1
    agent_id: str | None = None
    environment_id: str | None = None
    heartbeat_at: str | None = None
    idempotency_key: str | None = None
    status_reason: str | None = None
    cancel_requested_at: str | None = None
    timeout_seconds: int | None = None
    waiting_seconds: float = 0.0
    resume_generation: int = field(default=0, repr=False)
    # Owner and claim information are private. Never hydrate them from metadata.
    process_owner: dict[str, Any] | None = field(default=None, repr=False)
    claim_id: str | None = field(default=None, repr=False)
    claim_started_at: str | None = field(default=None, repr=False)

    @property
    def terminal(self) -> bool:
        """Return whether the record is terminal."""
        return self.status in TERMINAL_RUNTIME_JOB_STATUSES

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary."""
        result = _decode_json(self.result_json)
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "parent_run_id": self.parent_run_id,
            "attempt_number": self.attempt_number,
            "agent_id": self.agent_id,
            "environment_id": self.environment_id,
            "heartbeat_at": self.heartbeat_at,
            "idempotency_key": self.idempotency_key,
            "status_reason": self.status_reason,
            "cancel_requested_at": self.cancel_requested_at,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "cancel_requested": self.cancel_requested,
            "cancel_reason": self.cancel_reason,
            "result_summary": self.result_summary,
            "result": result,
            "error": self.error,
            "metadata": dict(self.metadata or {}),
            "durable": True,
        }


def build_runtime_job_record(
    *,
    job_id: str,
    kind: str,
    status: str,
    project_id: str | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    started_at: str | None = None,
    updated_at: str | None = None,
    finished_at: str | None = None,
    cancel_requested: bool = False,
    cancel_reason: str | None = None,
    result: Any | None = None,
    result_summary: str | None = None,
    error: str | None = None,
    metadata: dict[str, Any] | None = None,
    parent_run_id: str | None = None,
    attempt_number: int = 1,
    agent_id: str | None = None,
    environment_id: str | None = None,
    heartbeat_at: str | None = None,
    idempotency_key: str | None = None,
    status_reason: str | None = None,
    cancel_requested_at: str | None = None,
    timeout_seconds: int | None = None,
    process_owner: dict[str, Any] | None = None,
    claim_id: str | None = None,
    claim_started_at: str | None = None,
) -> RuntimeJobRecord:
    """Build a durable runtime job record with capped result/error fields."""
    now = datetime.now(timezone.utc).isoformat()
    encoded_result = encode_result_json(result)
    return RuntimeJobRecord(
        job_id=job_id,
        kind=kind,
        status=status,
        project_id=project_id,
        task_id=task_id,
        session_id=session_id,
        started_at=started_at or now,
        updated_at=updated_at or now,
        finished_at=finished_at,
        cancel_requested=cancel_requested,
        cancel_reason=_truncate(cancel_reason, RUNTIME_JOB_ERROR_LIMIT),
        result_summary=_truncate(
            result_summary if result_summary is not None else summarize_result(result),
            RUNTIME_JOB_RESULT_SUMMARY_LIMIT,
        ),
        result_json=encoded_result,
        error=_truncate(error, RUNTIME_JOB_ERROR_LIMIT),
        metadata=dict(metadata or {}),
        parent_run_id=parent_run_id,
        attempt_number=attempt_number,
        agent_id=agent_id,
        environment_id=environment_id,
        heartbeat_at=heartbeat_at,
        idempotency_key=idempotency_key,
        status_reason=status_reason,
        cancel_requested_at=cancel_requested_at,
        timeout_seconds=timeout_seconds,
        process_owner=process_owner,
        claim_id=claim_id,
        claim_started_at=claim_started_at,
    )


def summarize_result(result: Any | None) -> str | None:
    """Return a compact summary for a runtime result payload."""
    if result is None:
        return None
    if isinstance(result, dict):
        for key in ("message", "summary", "status", "completion_type"):
            value = result.get(key)
            if value:
                return _truncate(str(value), RUNTIME_JOB_RESULT_SUMMARY_LIMIT)
        if "result" in result:
            return _truncate(str(result["result"]), RUNTIME_JOB_RESULT_SUMMARY_LIMIT)
    return _truncate(str(result), RUNTIME_JOB_RESULT_SUMMARY_LIMIT)


def encode_result_json(result: Any | None) -> str | None:
    """Encode a JSON result payload with a conservative size cap."""
    if result is None:
        return None
    try:
        encoded = json.dumps(result, default=str)
    except (TypeError, ValueError):
        encoded = json.dumps({"repr": str(result)})
    if len(encoded) <= RUNTIME_JOB_RESULT_JSON_LIMIT:
        return encoded

    wrapper = {"truncated": True, "limit": RUNTIME_JOB_RESULT_JSON_LIMIT, "preview": ""}
    wrapper_overhead = len(json.dumps(wrapper))
    preview_budget = max(0, RUNTIME_JOB_RESULT_JSON_LIMIT - wrapper_overhead)
    wrapper["preview"] = _truncate(encoded, preview_budget) or ""
    wrapped = json.dumps(wrapper)
    if len(wrapped) <= RUNTIME_JOB_RESULT_JSON_LIMIT:
        return wrapped
    # JSON escaping can add a few bytes after preview truncation. Recompute with
    # a smaller preview until the complete serialized payload is within cap.
    while wrapper["preview"] and len(wrapped) > RUNTIME_JOB_RESULT_JSON_LIMIT:
        wrapper["preview"] = wrapper["preview"][:-1]
        wrapped = json.dumps(wrapper)
    return wrapped[:RUNTIME_JOB_RESULT_JSON_LIMIT]


def _decode_json(value: str | None) -> Any | None:
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {"raw": value}


def _truncate(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit == 1:
        return "…"
    return value[: limit - 1] + "…"


__all__ = [
    "TERMINAL_RUNTIME_JOB_STATUSES",
    "RuntimeJobRecord",
    "build_runtime_job_record",
    "encode_result_json",
    "summarize_result",
]
