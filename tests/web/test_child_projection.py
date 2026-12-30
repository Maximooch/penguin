"""Public completion contracts for local, WebSocket and durable Link replies."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.websockets import WebSocketDisconnect

from penguin.system.state import Session
from penguin.web import routes
from penguin.web.services.child_projection import project_child_result

if TYPE_CHECKING:
    from pathlib import Path

_TASK = "1" * 32
_PARENT = "2" * 32
_BODY = {
    "text": "review",
    "session_id": "chat",
    "client_message_id": "msg",
    "include_reasoning": True,
    "durable_request": True,
    "link_execution": {
        "workspace_id": "workspace",
        "user_id": "user",
        "run_id": "run",
        "requested_model_id": "test",
        "execution_source": "link_gateway",
        "provider_state_owner": "link_managed",
        "settlement_mode": "debit_link_credits",
    },
}


def _result() -> dict[str, Any]:
    return {
        "assistant_response": "review incomplete",
        "action_results": [{"tool": "spawn_sub_agent", "args": "private prompt"}],
        "status": "partial",
        "finish_status": "partial",
        "partial": True,
        "child_aggregation": {
            "complete": True,
            "successful": ["private bucket"],
            "children": [
                {
                    "task_id": _TASK,
                    "parent_task_id": _PARENT,
                    "agent_id": "reviewer",
                    "state": "unknown",
                    "terminal_outcome": "completed",
                    "lifecycle": "outcome_uncertain",
                    "summary": "private child answer",
                    "usage": {
                        "total_tokens": 100,
                        "input_tokens": -5,
                        "output_tokens": True,
                        "prompt": "private prompt",
                    },
                    "error": {
                        "diagnostic_id": "llm_ffee0011",
                        "message": "private provider detail",
                        "retryable": True,
                    },
                    "evidence_ref": "private file",
                }
            ],
        },
    }


def _turn(failed: bool) -> dict[str, Any]:
    result = _result()
    if failed:
        result.pop("partial")
        result.pop("finish_status")
        result.update(
            status="provider_error",
            assistant_response="private failed continuation",
            error={"category": "network", "message": "private provider error"},
        )
        result["child_aggregation"]["children"].append(
            {"agent_id": "reader", "task_id": "4" * 32, "state": "completed"}
        )
    return result


def _check(response: dict[str, Any], failed: bool) -> None:
    snapshot = response["child_aggregation"]
    assert not snapshot["complete"] and snapshot["settled"]
    assert snapshot["unavailable"] == [_TASK]
    assert snapshot["successful"] == (["4" * 32] if failed else [])
    item = snapshot["children"][0]
    assert item["terminal_outcome"] == "unknown"
    assert item["parent_task_id"] == _PARENT
    assert item["error"] == {
        "code": "outcome_uncertain",
        "diagnostic_id": "llm_ffee0011",
        "retryable": True,
    }
    assert item["evidence_ref"] == f"agent-task:{_TASK}"
    assert item["usage"] == {"total_tokens": 100}
    assert "private" not in repr(snapshot)
    assert response["partial"] is True
    if failed:
        assert response["status"] == "provider_error"
        assert response["response"] == ""
        assert "private" not in repr(response["error"])
        assert snapshot["children"][1]["evidence_ref"] == "agent-task:" + "4" * 32
    else:
        assert response["finish_status"] == "partial"
        assert response["status"] == "partial"


@pytest.mark.parametrize("failed", [False, True])
def test_link_durable_reply_projects_once_and_replays_only_public_evidence(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    core = link_runtime.core
    core.process = AsyncMock(return_value=_turn(failed))
    assert link_runtime.store.save_session(Session(id="chat"))
    monkeypatch.setattr(
        routes, "resolve_link_inference_runtime", lambda *_: (None, None)
    )
    for _ in range(2):
        response = link_runtime.client.post(
            "/api/v1/chat/message", json=_BODY, headers=link_runtime.link
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "private" not in response.text
        assert "reasoning" not in body
        assert body["action_results"] == []
        assert body["response"] == ("" if failed else "review incomplete")
        _check(body, failed)
    assert core.process.await_count == 1


def test_malformed_fields_do_not_create_evidence_or_copy_arbitrary_data() -> None:
    result = _result()
    children = result["child_aggregation"]["children"]
    children[0]["error"]["diagnostic_id"] = "private token"
    children.extend(
        [
            None,
            {"agent_id": "private value", "task_id": _TASK},
            {"agent_id": "b", "task_id": "private-file"},
            {"agent_id": "c", "task_id": "3" * 32, "state": "running"},
        ]
    )
    response = project_child_result({"reasoning": "private"}, result, link=True)
    assert "private" not in repr(response)
    assert "private" in repr(result)
    projection = response["child_aggregation"]
    assert not projection["settled"]
    assert projection["running"] == ["3" * 32]
    assert all(item["evidence_ref"] is None for item in projection["children"][1:])
    unchanged = {"action_results": ["ordinary"], "reasoning": "requested"}
    assert project_child_result(unchanged.copy(), {}, link=True) == unchanged


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_local_http_and_websocket_preserve_local_tool_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    core = SimpleNamespace(
        runtime_config=SimpleNamespace(
            workspace_root=str(tmp_path),
            project_root=str(tmp_path),
            active_root=str(tmp_path),
        ),
        _opencode_session_directories={},
        process=AsyncMock(return_value=_turn(failed)),
    )
    monkeypatch.setattr(routes, "_queue_session_title_refresh", MagicMock())
    monkeypatch.setattr(routes, "_setup_approval_websocket_callbacks", MagicMock())
    monkeypatch.setattr(routes, "_setup_question_event_callbacks", MagicMock())
    monkeypatch.setattr(routes, "require_websocket_auth", AsyncMock())
    monkeypatch.setattr(routes.CLIEventBus, "get_sync", MagicMock())
    request = {"text": "review", "directory": str(tmp_path), "session_id": "chat"}
    http = await routes.handle_chat_message(
        routes.MessageRequest(**request), core=cast("Any", core)
    )
    closed = asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if not sent:
            return request
        await closed.wait()
        raise WebSocketDisconnect()

    async def send(data: dict[str, Any]) -> None:
        sent.append(data)
        if data["event"] in {"complete", "error"}:
            closed.set()

    ws = SimpleNamespace(
        accept=AsyncMock(),
        receive_json=receive,
        send_json=send,
        client_state=SimpleNamespace(name="CONNECTED"),
    )
    await asyncio.wait_for(
        routes.stream_chat(cast("Any", ws), core=cast("Any", core)), 5
    )
    assert sent[-1]["event"] == ("error" if failed else "complete"), sent
    for response in [http, sent[-1]["data"]]:
        _check(response, failed)
        assert response["action_results"] == _result()["action_results"]
