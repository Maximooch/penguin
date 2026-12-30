"""Exercise the complete documented tool catalog on an in-memory MCP server."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.integrations.mcp.server import build_penguin_mcp_server
from penguin.integrations.mcp.server_tools import runmode
from penguin.system.checkpoint_manager import CheckpointManager, CheckpointType
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import Message, MessageCategory

memory = pytest.importorskip("mcp.shared.memory")
types = pytest.importorskip("mcp.types")

_REFERENCE = (
    Path(__file__).resolve().parents[2] / "docs/docs/api_reference/mcp-tools.md"
)
_BLUEPRINT = """title: Guide
project_key: GUIDE
items:
  - id: INTRO
    title: Write the introduction
    description: Explain local setup
    acceptance_criteria: [The command runs]
"""


class _FixtureTools:
    """Scope real file tools to one tiny synthetic repository."""

    def __init__(self, runtime: SimpleNamespace) -> None:
        self.tools = runtime.core.tool_manager
        root = str(runtime.repository)
        self.context = ExecutionContext(
            directory=root, project_root=root, workspace_root=root
        )
        (runtime.repository / "guide.py").write_bytes(b'print("Hello")\n')

    def get_local_tools(self) -> list[dict[str, Any]]:
        return self.tools.get_local_tools()

    def execute_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        with execution_context_scope(self.context):
            return self.tools.execute_tool(name, arguments)


async def _example_server(
    runtime: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    # Capture the real job admission receipt before a background worker starts.
    # No worker, subprocess or provider can be launched from a documentation case.
    monkeypatch.setattr(
        runmode,
        "threading",
        SimpleNamespace(
            RLock=threading.RLock,
            Thread=lambda **kwargs: SimpleNamespace(
                start=lambda: None, is_alive=lambda: True
            ),
        ),
    )
    monkeypatch.setattr(
        "penguin.integrations.mcp.server_tools.dynamic.load_limits",
        lambda: runtime.limits,
    )
    core = runtime.core
    manager = core.conversation_manager
    checkpoints = CheckpointManager(tmp_path, manager.session_manager)
    manager.checkpoint_manager = checkpoints
    core.list_checkpoints = checkpoints.list_checkpoints
    session = runtime.parent.session
    session.messages[-1].content = "Review setup"
    session.metadata["title"] = "Review setup"
    runtime.proposal = runtime.proposal.model_copy(
        update={
            "steps": tuple(
                step.model_copy(update={"title": title, "prompt": prompt})
                for step, (title, prompt) in zip(
                    runtime.proposal.steps,
                    (
                        ("Setup", "Check setup instructions."),
                        ("Examples", "Review the sample output."),
                        ("Review", "Review each finding."),
                        ("Report", "Write a short report."),
                    ),
                    strict=True,
                )
            )
        }
    )
    checkpoint = await checkpoints.create_checkpoint(
        session, session.messages[-1], CheckpointType.MANUAL
    )
    assert checkpoint
    runtime.checkpoint = checkpoint
    session.add_message(
        Message("assistant", "I reviewed the setup.", MessageCategory.DIALOG)
    )
    assert manager.session_manager.save_session(session)
    return build_penguin_mcp_server(
        _FixtureTools(runtime),
        core=core,
        expose_runtime_tools=True,
        checkpoint_restore_session=session.id,
        expose_resources=False,
        expose_prompts=False,
    )


async def _collect(client: Any, runtime: SimpleNamespace) -> dict[str, Any]:
    examples: dict[str, Any] = {}

    async def call(name: str, /, **arguments: Any) -> Any:
        full_name = (
            "penguin_" + name
            if name.startswith(
                (
                    "pm_",
                    "blueprint_",
                    "runmode_",
                    "ituv_",
                    "workflow_",
                    "session_",
                    "artifacts_",
                    "checkpoint",
                )
            )
            else name
        )
        response = await client.call_tool(full_name, arguments)
        assert not response.isError, (full_name, response)
        text = response.content[0].text
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            result = text
        examples[full_name] = {"arguments": arguments, "result": result}
        return result

    await call("read_file", path="guide.py")
    await call("list_files", path=".")
    await call("find_file", filename="*.py", search_path=".")
    await call("grep_search", pattern="Hello", scope="files")
    await call("analyze_project", directory=".", format="json")

    await call("pm_list_projects", status="active")
    project = (
        await call("pm_create_project", name="Guide", description="Local setup")
    )["project"]["id"]
    await call("pm_get_project", project_id=project)
    task = (
        await call("pm_create_task", project_id=project, title="Write the introduction")
    )["task"]["id"]
    await call("pm_get_task", task_id=task)
    await call("pm_list_tasks", project_id=project, readiness="ready")
    await call(
        "pm_update_task", task_id=task, changes={"metadata": {"audience": "developers"}}
    )

    await call("blueprint_lint", content=_BLUEPRINT, format="yaml")
    await call("blueprint_graph", content=_BLUEPRINT, format="yaml")
    await call("blueprint_sync", content=_BLUEPRINT, format="yaml", project_id=project)
    await call("blueprint_status", project_id=project)

    await call("ituv_capabilities")
    await call("ituv_status", project_id=project, include_ready=False)
    await call("ituv_frontier", project_id=project)
    await call(
        "ituv_signal", task_id=task, action="block", reason="Waiting for examples"
    )
    await call("ituv_mark_ready_for_review", task_id=task, response="Ready for review")
    await call(
        "ituv_record_artifact", task_id=task, key="guide", kind="file", path="guide.py"
    )

    await call("runmode_capabilities")
    job = (await call("runmode_start_task", task_id=task))["job"]["job_id"]
    await call("runmode_list_jobs", project_id=project)
    await call("runmode_get_job", job_id=job)
    await call("runmode_cancel_job", job_id=job, reason="Change of plan")
    await call("runmode_start_project", project_id=project)
    await call("runmode_resume_clarification", task_id=task, answer="Use Python 3.11")

    session = runtime.parent.session.id
    await call("session_list", limit=1)
    await call("session_summary", session_id=session, message_limit=1)
    await call("artifacts_list", task_id=task)
    await call("checkpoints_list", session_id=session, limit=1)
    await call(
        "checkpoint_restore", session_id=session, checkpoint_id=runtime.checkpoint
    )

    plan = await call(
        "workflow_plan_dynamic",
        objective="Review the source files",
        source_session_id=session,
        project_id=runtime.project.id,
    )
    workflow = plan["workflow_id"]
    await call(
        "workflow_start_dynamic", workflow_id=workflow, plan_digest=plan["plan_digest"]
    )
    await call("workflow_get", workflow_id=workflow)
    await call("workflow_list", limit=1)
    await call("workflow_artifacts", workflow_id=workflow)
    await call("workflow_signal", workflow_id=workflow, signal="cancel")
    return examples


def _public_examples(records: dict[str, Any], root: Path) -> dict[str, Any]:
    """Replace only variable fixture data. Preserve relationships between IDs."""
    aliases: dict[str, str] = {}

    def alias(match: re.Match[str]) -> str:
        token = match.group()
        if token not in aliases:
            serial = len(aliases) + 1
            if "-" in token:
                replacement = f"00000000-0000-4000-8000-{serial:012x}"
            elif "_" in token:
                kind, suffix = token.rsplit("_", 1)
                if kind.startswith(("cp_", "session_")):
                    kind = kind.split("_")[0] + "_20260101_120000"
                replacement = f"{kind}_{serial:0{len(suffix)}x}"
            else:
                replacement = f"{serial:0{len(token)}x}"
            aliases[token] = replacement
        return aliases[token]

    def public(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {field: public(item, field) for field, item in value.items()}
        if isinstance(value, list):
            return [public(item) for item in value]
        if key in ("created", "updated") and isinstance(value, int):
            return 1767268800000
        if not isinstance(value, str):
            return value
        if value.startswith("20") and re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d.*", value
        ):
            return "2026-01-01T12:00:00" + (
                "+00:00" if value.endswith(("+00:00", "Z")) else ""
            )
        if key == "version" and value != "0.1.0":
            return "0.9.4"
        if key == "title" and re.fullmatch(r"Session [0-9a-f]{8}", value):
            return (
                "Session "
                + aliases[
                    records["penguin_session_list"]["result"]["sessions"][0]["id"]
                ][-8:]
            )
        if str(root) in value:
            value = value.replace(str(root), "/demo").replace("\\", "/")
        return re.sub(
            r"\b(?:(?:cp|session)_\d{8}_\d{6}_[0-9a-f]{8}|msg_[0-9a-f]{8}|"
            r"(?:dyn|wfr)_[0-9a-f]{32}|audit_[0-9a-f]{20}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|"
            r"[0-9a-f]{64}|[0-9a-f]{16})\b",
            alias,
            value,
        )

    return public(records)


@pytest.mark.asyncio
async def test_mcp_catalog_examples(
    runtime: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def decline(*args: Any) -> Any:
        return types.ElicitResult(action="decline")

    server = await _example_server(runtime, tmp_path, monkeypatch)
    async with memory.create_connected_server_and_client_session(
        server.create_fastmcp(),
        elicitation_callback=decline,
    ) as client:
        schemas = {
            tool.name: tool.inputSchema for tool in (await client.list_tools()).tools
        }
        examples = await _collect(client, runtime)
    assert examples.keys() == schemas.keys()
    for name, example in examples.items():
        assert example["arguments"].keys() <= schemas[name]["properties"].keys(), name
    clean = _public_examples(examples, tmp_path)
    content = _REFERENCE.read_text(encoding="utf-8").split("## JSON tool examples", 1)[
        1
    ]
    examples_in_guide = re.findall(
        r"^### `(\w+)`\n\n```json\n(.*?)\n```", content, re.MULTILINE | re.DOTALL
    )
    assert len(examples_in_guide) == len(schemas)
    assert {name for name, _ in examples_in_guide} == schemas.keys()
    for name, fragment in examples_in_guide:
        assert json.loads(fragment) == clean[name], name
    assert not runtime.wire.requests
