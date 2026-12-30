"""Format OpenCode approval events for session subscribers."""

from __future__ import annotations

from typing import Any

__all__ = [
    "approval_request_to_permission_payload",
    "approval_request_to_permission_reply_payload",
    "permission_name_for_request",
]


def _permission_name_for_request(request_dict: dict[str, Any]) -> str:
    tool_name = request_dict.get("tool_name")
    if isinstance(tool_name, str):
        mapping = {
            "read_file": "read",
            "enhanced_read": "read",
            "list_files": "list",
            "get_file_map": "list",
            "find_file": "glob",
            "grep_search": "grep",
            "edit_file": "edit",
            "apply_patch": "edit",
            "create_folder": "edit",
            "create_file": "edit",
            "write_file": "edit",
            "write_to_file": "edit",
            "enhanced_write": "edit",
            "patch_file": "edit",
            "patch_files": "edit",
            "apply_diff": "edit",
            "edit_with_pattern": "edit",
            "replace_lines": "edit",
            "insert_lines": "edit",
            "delete_lines": "edit",
            "multiedit_apply": "edit",
            "execute_command": "bash",
            "code_execution": "bash",
            "webfetch": "webfetch",
            "delegate_explore_task": "task",
            "delegate": "task",
            "spawn_sub_agent": "task",
        }
        mapped = mapping.get(tool_name.strip())
        if mapped:
            return mapped

    operation = request_dict.get("operation")
    if isinstance(operation, str):
        op = operation.strip().lower()
        if op.startswith("filesystem.read"):
            return "read"
        if op.startswith("filesystem.list"):
            return "list"
        if op.startswith("filesystem"):
            return "edit"
        if op.startswith("process"):
            return "bash"
        if op.startswith("network.fetch"):
            return "webfetch"
    return "tool"


def _approval_request_to_permission_payload(
    request_dict: dict[str, Any],
) -> dict[str, Any]:
    context = request_dict.get("context")
    context_data = context if isinstance(context, dict) else {}
    resource = request_dict.get("resource")
    resources = context_data.get("resources")
    patterns = (
        resources
        if isinstance(resources, list) and resources
        else [resource]
        if isinstance(resource, str) and resource.strip()
        else ["*"]
    )

    metadata: dict[str, Any] = {
        "reason": request_dict.get("reason"),
        "operation": request_dict.get("operation"),
        "tool_name": request_dict.get("tool_name"),
        "resource": request_dict.get("resource"),
        "can_enable_full_access": context_data.get("can_enable_full_access", False),
    }
    wave_deferred = context_data.get("wave_deferred_calls")
    if isinstance(wave_deferred, list) and wave_deferred:
        metadata["wave_deferred_calls"] = [str(item) for item in wave_deferred]
    tool_input = context_data.get("tool_input")
    if isinstance(tool_input, dict):
        metadata.update(tool_input)

    payload: dict[str, Any] = {
        "id": request_dict.get("id"),
        "sessionID": request_dict.get("session_id") or "",
        "permission": _permission_name_for_request(request_dict),
        "patterns": patterns,
        "always": patterns,
        "metadata": metadata,
    }

    if _permission_name_for_request(request_dict) == "edit":
        metadata.setdefault("filepath", patterns[0])

    tool_payload = context_data.get("tool")
    if isinstance(tool_payload, dict):
        message_id = tool_payload.get("messageID")
        call_id = tool_payload.get("callID")
        if isinstance(message_id, str) and isinstance(call_id, str):
            payload["tool"] = {
                "messageID": message_id,
                "callID": call_id,
            }

    return payload


def _approval_request_to_permission_reply_payload(
    request_dict: dict[str, Any],
) -> dict[str, Any]:
    status = request_dict.get("status")
    resolution_scope = request_dict.get("resolution_scope")
    if status == "approved":
        reply = "always" if resolution_scope in {"session", "pattern"} else "once"
    else:
        reply = "reject"
    return {
        "sessionID": request_dict.get("session_id") or "",
        "requestID": request_dict.get("id"),
        "reply": reply,
    }


permission_name_for_request = _permission_name_for_request
approval_request_to_permission_payload = _approval_request_to_permission_payload
approval_request_to_permission_reply_payload = (
    _approval_request_to_permission_reply_payload
)
