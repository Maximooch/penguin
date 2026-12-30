"""Opt-in detached gateway test with loopback sockets and fake credentials."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from penguin.daemon import control
from penguin.daemon.client import _exchange, connect_info, rpc
from penguin.daemon.state import GatewayBusy, Layout, gateway_owner, resolve_workspace
from penguin.skills import packages

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.e2e


def _output(prompt: str, index: int, project: Path) -> dict[str, Any]:
    """Script real tool calls for a heartbeat and a read-only webhook turn."""
    text = f"local-reply-{index}"
    if "monitor-check" in prompt:
        name = "finish_task"
        args = {"status": "done", "summary": text}
    elif "relay-question" in prompt and "function_call_output" not in prompt:
        name = "write_file"
        args = {"path": str(project / "relay-write.txt"), "content": "test"}
    else:
        return {
            "type": "message",
            "id": f"msg_{index}",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    return {
        "type": "function_call",
        "id": f"fc_{index}",
        "call_id": f"call_{index}",
        "name": name,
        "arguments": json.dumps(args),
        "status": "completed",
    }


def _sse(response: dict[str, Any]) -> bytes:
    """Emit the same ordered Responses events as a streaming provider."""
    message = response["output"][0]
    initial = {**message, "status": "in_progress"}
    ref = {"item_id": message["id"], "output_index": 0}
    if message["type"] == "function_call":
        initial["arguments"] = ""
        arguments = message["arguments"]
        deltas = [
            {
                "type": "response.function_call_arguments.delta",
                **ref,
                "delta": arguments,
            },
            {
                "type": "response.function_call_arguments.done",
                **ref,
                "arguments": arguments,
                "name": message["name"],
            },
        ]
    else:
        initial["content"] = []
        part = message["content"][0]
        ref["content_index"] = 0
        deltas = [
            {
                "type": "response.content_part.added",
                **ref,
                "part": {**part, "text": ""},
            },
            {
                "type": "response.output_text.delta",
                **ref,
                "delta": part["text"],
                "logprobs": [],
            },
            {
                "type": "response.output_text.done",
                **ref,
                "text": part["text"],
                "logprobs": [],
            },
            {"type": "response.content_part.done", **ref, "part": part},
        ]
    events = [
        {
            "type": "response.created",
            "response": {**response, "status": "in_progress", "output": []},
        },
        {"type": "response.output_item.added", "output_index": 0, "item": initial},
        *deltas,
        {"type": "response.output_item.done", "output_index": 0, "item": message},
        {"type": "response.completed", "response": response},
    ]
    for sequence, event in enumerate(events):
        event["sequence_number"] = sequence
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


@pytest.fixture
def provider(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[dict[str, Any]]]:
    """Serve an OpenAI-compatible Responses transport on an ephemeral local port."""
    requests: list[dict[str, Any]] = []

    class FakeProvider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            """Keep test output independent of HTTP server access logging."""

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            requests.append(body)
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            index = len(requests)
            message = _output(json.dumps(body["input"]), index, project)
            response = {
                "id": f"resp_{index}",
                "model": "test-model",
                "object": "response",
                "created_at": int(time.time()),
                "status": "completed",
                "output": [message],
                "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            }
            if body.get("stream"):
                encoded = _sse(response)
                media_type = "text/event-stream"
            else:
                encoded = json.dumps(response).encode()
                media_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}/v1"
    for key, value in {
        "PENGUIN_DEFAULT_MODEL": "test-model",
        "PENGUIN_DEFAULT_PROVIDER": "openai_compatible",
        "PENGUIN_CLIENT_PREFERENCE": "native",
        "PENGUIN_API_BASE": base,
        "OPENAI_BASE_URL": base,
        "OPENAI_COMPATIBLE_API_KEY": "local-only-test",
        "OPENAI_API_KEY": "local-only-test",
        "PENGUIN_WEBHOOK_KEY": "relay-only-test",
        "PENGUIN_PROVIDER_CREDENTIALS_STORE": str(project.parent / "credentials.json"),
        "PENGUIN_PROVIDER_AUTH_STORE": str(project.parent / "providers.json"),
        "PENGUIN_AUTH_ENABLED": "false",
        "PENGUIN_NO_SETUP": "1",
        "NO_PROXY": "127.0.0.1,localhost",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(project)
    try:
        yield requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


async def _receive_heartbeat() -> dict[str, Any]:
    """Wait for the subscription handshake before scheduling a real Engine turn."""
    spec = {
        "id": "morning",
        "interval_seconds": 2,
        "prompt": "monitor-check",
        "delivery": {"channel": "channel", "target": "cli"},
    }
    async with _exchange("deliveries.subscribe") as (_, socket, ack):
        assert ack == {"subscribed": True}
        await rpc("jobs.add", spec)
        try:
            frame = json.loads(await asyncio.wait_for(socket.recv(), timeout=15))
        finally:
            await rpc("jobs.remove", {"id": spec["id"]})
    assert frame["method"] == "delivery"
    result = frame["params"]
    assert result["job_id"] == "morning" and result["text"] == "local-reply-1"
    async with asyncio.timeout(5):
        while True:
            (run,) = await rpc("jobs.runs", {"id": "morning"})
            if run["finished"] is not None:
                break
            await asyncio.sleep(0.05)
    assert run["status"] == "pending_review"
    assert run["delivery_status"] == "delivered"
    assert run["run_id"] == result["run_id"]
    assert run["session_id"] == result["session_id"]
    messages = await rpc("sessions.get", {"id": run["session_id"]})
    assert messages[-1]["text"] == result["text"]
    return run


def test_detached_heartbeat_uses_token_cache_and_private_delivery(
    project: Path,
    provider: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
) -> None:
    """An operator can use the default token cache with no extra SDK or API key."""
    monkeypatch.delenv("PENGUIN_API_KEYS")
    workspace = project / ".penguin" / "workspace"
    (workspace / "SYSTEM.md").write_text("initial-instructions")
    (workspace / "MEMORY.md").write_text("private-notes")
    layout = Layout.for_workspace(resolve_workspace(None), project=project)
    boot = control.start(layout, "127.0.0.1", unused_tcp_port, timeout=60)
    try:
        info = gateway_owner(layout)
        assert info and boot["pid"] == info.pid
        assert connect_info()[0] == info
        assert asyncio.run(rpc("status"))["model_ready"]
        (workspace / "SYSTEM.md").write_text("changed-instructions")
        run = asyncio.run(_receive_heartbeat())
        assert run["session_id"].startswith("gw_job_")
        _, key = connect_info()
        path = f"/api/v1/runs/{run['run_id']}"
        with httpx.Client(base_url=info.url, trust_env=False) as http:
            assert http.get(path).status_code in {401, 403}
            http.headers["X-API-Key"] = key
            status = http.get(path).raise_for_status().json()
            assert status["kind"] == "scheduled_job"
            for field in ("run_id", "status", "session_id", "agent_id"):
                assert status[field] == run[field]
            events = http.get(status["links"]["events"]).raise_for_status().json()
            assert [entry["type"] for entry in events["events"]] == [
                "run.running",
                "action.prepared",
                "action.dispatching",
                "action.acknowledged",
                "run.pending_review",
                "delivery.pending",
                "delivery.dispatching",
                "delivery.delivered",
            ]
            assert http.get(status["links"]["evidence"]).json() == {"evidence": []}
            for sensitive in ("monitor-check", "local-reply-1", key):
                assert sensitive not in json.dumps([status, events, run])
        assert len(provider) == 1
        prompt = json.dumps(provider[0])
        assert "changed-instructions" in prompt
        assert "private-notes" not in prompt and "initial-instructions" not in prompt
        assert asyncio.run(rpc("jobs.list")) == []
        assert gateway_owner(layout) == info
    finally:
        control.stop(layout, timeout=45)
    assert not gateway_owner(layout)


async def _exercise_mcp(url: str) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with httpx.AsyncClient(
        headers={"X-API-Key": "operator-test-key"}, trust_env=False
    ) as http:
        async with streamable_http_client(url + "/mcp/", http_client=http) as (
            reader,
            writer,
            _,
        ):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                tools = await client.list_tools()
                assert {"read_file", "penguin_chat"} <= {
                    tool.name for tool in tools.tools
                }
                result = await client.call_tool(
                    "penguin_chat", {"text": "mcp-question"}
                )
                assert not result.isError
                assert "local-reply-" in result.content[0].text


def test_detach_auth_rpc_reload_persistence_and_shutdown(
    project: Path, provider: list[dict[str, Any]], unused_tcp_port: int
) -> None:
    """Reload a live worker and resume a real conversation from the previous one."""
    pytest.importorskip("mcp")
    config = project / ".penguin" / "config.yml"
    config.write_text("gateway:\n  mcp: true\n  concurrency: 2\n")
    workspace = project / ".penguin" / "workspace"
    (workspace / "SYSTEM.md").write_text("shared-system-rule")
    (workspace / "MEMORY.md").write_text("main-session-only")
    packages.install(str(packages.create("sample", project)))
    layout = Layout.for_workspace(resolve_workspace(None), project=project)
    boot = control.start(layout, "127.0.0.1", unused_tcp_port, timeout=60)
    try:
        info = gateway_owner(layout)
        assert info and boot["generation"] == 1 and boot["ready"]
        assert info.port and info.project == str(project.resolve())
        assert control.start(layout, info.host, info.port, timeout=1)["pid"] == info.pid
        with pytest.raises(GatewayBusy, match="different project"):
            control.start(
                Layout.for_workspace(layout.workspace), info.host, info.port, timeout=1
            )
        with httpx.Client(base_url=info.url, trust_env=False, timeout=20) as http:
            assert http.get("/api/v1/health").is_success
            assert "control.js" in http.get("/dashboard").text
            assert http.get("/static/control.css").is_success
            assert http.post("/mcp/", json={}).status_code == 401
            assert (
                http.post("/api/v1/gateway/webhook", json={"text": "x"}).status_code
                == 401
            )
            status = asyncio.run(rpc("status"))
            assert status["packages"] == ["sample"] and "mcp" in status["channels"]
            result = asyncio.run(rpc("chat", {"text": "first-question"}))
            assert "run_id" not in result
            assert result["text"] == "local-reply-1"
            usage = [
                event
                for event in asyncio.run(rpc("status"))["events"]
                if event["event"] == "token_update"
            ]
            assert usage and usage[-1]["current_tokens"] > 0
            assert "main-session-only" in json.dumps(provider[0])
            hook = http.post(
                "/api/v1/gateway/webhook",
                headers={"X-Penguin-Webhook-Key": "relay-only-test"},
                json={"event": {"text": "relay-question"}},
            )
            assert hook.status_code == 200 and hook.json()["text"] == "local-reply-3"
            assert "permission_denied" in json.dumps(provider[2]["input"])
            assert not (project / "relay-write.txt").exists()
            asyncio.run(_exercise_mcp(info.url))
            assert len(provider) == 4
            assert all("main-session-only" not in json.dumps(r) for r in provider[1:])
            assert all("shared-system-rule" in json.dumps(r) for r in provider)
        asyncio.run(
            rpc(
                "jobs.add",
                {"id": "persist", "interval_seconds": 3600, "prompt": "report"},
            )
        )
        edit = asyncio.run(rpc("config.read"))
        edit["text"] = "gateway:\n  mcp: false\n  concurrency: 1\n"
        asyncio.run(rpc("config.save", edit))
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            next_info = gateway_owner(layout)
            if (
                next_info
                and next_info.generation > info.generation
                and control.probe(next_info)[1]
            ):
                break
            time.sleep(0.1)
        else:
            pytest.fail("The new worker never became ready")
        assert next_info.pid == info.pid and next_info.port == info.port
        assert next_info.instance_id == info.instance_id
        status = asyncio.run(rpc("status"))
        assert "mcp" not in status["channels"] and status["jobs"][0]["id"] == "persist"
        resumed = asyncio.run(
            rpc("chat", {"text": "second-question", "session_id": result["session_id"]})
        )
        assert resumed["text"] == "local-reply-5"
        assert "first-question" in json.dumps(
            provider[-1]
        ) and "relay-question" not in json.dumps(provider[-1])
        assert len(asyncio.run(rpc("sessions.get", {"id": result["session_id"]}))) == 4
    finally:
        control.stop(layout, timeout=45)
    assert not gateway_owner(layout)
    assert not layout.pid.exists()
    assert not any(
        "operator-test-key" in line
        for line in control.log_lines(layout, count=300, follow=False)
    )
