"""Expose selected Penguin tools through a real MCP server."""

from __future__ import annotations

import inspect
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import Field

try:  # pragma: no cover - import availability depends on optional extra
    from mcp.server.fastmcp import FastMCP

    HAS_MCP_SERVER_SDK = True
except ImportError:  # pragma: no cover - exercised when optional extra missing
    FastMCP = None  # type: ignore[assignment]
    HAS_MCP_SERVER_SDK = False

from penguin.integrations.mcp.server_resources import (
    register_penguin_resources_and_prompts,
)
from penguin.integrations.mcp.server_tools import (
    MCPServerTool,
    RunModeJobRegistry,
    build_blueprint_tools,
    build_ituv_tools,
    build_pm_tools,
    build_runmode_tools,
    build_session_tools,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from penguin.tools.tool_manager import ToolManager

logger = logging.getLogger(__name__)

DEFAULT_EXPOSED_TOOLS = (
    "read_file",
    "list_files",
    "find_file",
    "grep_search",
    "analyze_project",
    "penguin_pm_*",
    "penguin_blueprint_*",
    "penguin_runmode_*",
    "penguin_ituv_*",
    "penguin_workflow_*",
    "penguin_session_*",
    "penguin_artifacts_*",
    "penguin_checkpoints_*",
    "penguin_checkpoint_restore",
)

DEFAULT_DENIED_PATTERNS = (
    "mcp__*",
    "execute*",
    "run_*",
    "process_*",
    "browser_*",
    "pydoll_*",
    "create_*",
    "write_*",
    "patch_*",
    "delete_*",
    "apply_*",
    "edit_*",
    "reindex_workspace",
    "spawn_sub_agent",
    "delegate*",
    "send_message",
)

_OMITTED = object()
_JSON_TYPE_TO_PYTHON: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


@dataclass(frozen=True)
class PenguinMCPServerConfig:
    """Configuration for exposing Penguin as an MCP server."""

    name: str = "penguin"
    allow_tools: tuple[str, ...] = DEFAULT_EXPOSED_TOOLS
    deny_patterns: tuple[str, ...] = DEFAULT_DENIED_PATTERNS
    transport: str = "stdio"
    enabled: bool = True
    expose_pm_tools: bool = True
    expose_blueprint_tools: bool = True
    expose_runtime_tools: bool = False
    expose_session_tools: bool = True
    checkpoint_restore_session: str | None = None
    expose_resources: bool = True
    expose_prompts: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


class MCPServerUnavailableError(RuntimeError):
    """Raised when the optional MCP SDK server extra is unavailable."""


class PenguinMCPServer:
    """SDK-backed MCP server exposing selected Penguin ToolManager tools."""

    def __init__(
        self,
        tool_manager: ToolManager,
        config: PenguinMCPServerConfig | None = None,
        core: Any = None,
    ) -> None:
        self.config = config or PenguinMCPServerConfig()
        if self.config.transport == "streamable-http":
            from penguin.integrations.mcp.streamable_server import (
                _FileTools,
                _restricted,
            )

            self.tool_manager = _FileTools(tool_manager)
            self.config = _restricted(self.config)
            self.core = None
        elif self.config.transport == "stdio":
            self.tool_manager = tool_manager
            self.core = core or getattr(tool_manager, "_core", None)
        else:
            raise ValueError("Expected stdio or streamable-http MCP transport")
        project_manager = getattr(self.core, "project_manager", None)
        self._runmode_job_registry = RunModeJobRegistry(project_manager)
        self._runtime_tools = self._build_runtime_tools()
        self._runtime_tool_map = {tool.name: tool for tool in self._runtime_tools}

    def list_exposed_tools(self) -> list[dict[str, Any]]:
        """Return the selected ToolManager schemas exposed over MCP."""
        return self._select_tool_schemas()

    def create_fastmcp(self) -> Any:
        """Create and populate a FastMCP server instance."""
        if self.config.transport != "stdio":
            raise ValueError("Use create_http_app() for protected Streamable HTTP")
        if not HAS_MCP_SERVER_SDK or FastMCP is None:
            raise MCPServerUnavailableError(
                "MCP server SDK is not installed. Install with `penguin-ai[mcp]` "
                "on Python 3.10+."
            )

        from penguin.integrations.mcp.server_catalogs import CatalogServer

        mcp = CatalogServer(self)
        if self.config.expose_resources or self.config.expose_prompts:
            register_penguin_resources_and_prompts(mcp, self)
        return mcp

    def run(
        self,
        transport: str | None = None,
        *,
        port: int | None = None,
        token: str | None = None,
    ) -> None:
        """Run the FastMCP server."""
        selected_transport = transport or self.config.transport
        if selected_transport != self.config.transport:
            raise ValueError("Select the transport while building the MCP server")
        if selected_transport == "streamable-http":
            import asyncio

            from penguin.integrations.mcp.streamable_server import serve_http

            if port is None:
                raise ValueError("Specify a loopback port for Streamable HTTP")
            asyncio.run(serve_http(self, port=port, token=token))
            return
        self.create_fastmcp().run(transport="stdio")

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """Route an MCP call through ToolManager.execute_tool()."""
        if not self._is_allowed(tool_name):
            return json.dumps(
                {
                    "error": "tool_not_exposed",
                    "tool": tool_name,
                    "message": "This Penguin tool is not exposed over MCP.",
                },
                indent=2,
            )

        runtime_tool = self._runtime_tool_map.get(tool_name)
        if runtime_tool is not None:
            try:
                result = runtime_tool.handler(arguments or {})
            except Exception as exc:
                return json.dumps(
                    {
                        "error": "penguin_runtime_tool_failed",
                        "tool": tool_name,
                        "message": str(exc),
                    },
                    indent=2,
                    default=str,
                )
        else:
            result = self.tool_manager.execute_tool(tool_name, arguments or {})
        if isinstance(result, str):
            return result
        return json.dumps(result, indent=2, default=str)

    def _select_tool_schemas(self) -> list[dict[str, Any]]:
        schemas: list[dict[str, Any]] = []
        # A default Penguin server does not advertise upstream MCP tools.
        # Listing it must not run programs from the client configuration.
        local = getattr(self.tool_manager, "get_local_tools", None)
        lookup = (
            local
            if callable(local) and "mcp__*" in self.config.deny_patterns
            else self.tool_manager.get_tools
        )
        for schema in lookup():
            name = schema.get("name")
            if not isinstance(name, str) or not self._is_allowed(name):
                continue
            if (
                name.startswith("penguin_workflow_")
                or name == "penguin_checkpoint_restore"
            ):
                continue
            schemas.append(
                {
                    "name": name,
                    "description": schema.get("description", ""),
                    "input_schema": _object_schema(schema.get("input_schema")),
                }
            )
        for tool in self._runtime_tools:
            if self._is_allowed(tool.name):
                schemas.append(
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": _object_schema(tool.input_schema),
                    }
                )
        return schemas

    def _build_runtime_tools(self) -> list[MCPServerTool]:
        if self.core is None:
            return []
        tools: list[MCPServerTool] = []
        if self.config.expose_pm_tools:
            tools.extend(build_pm_tools(self.core))
        if self.config.expose_blueprint_tools:
            tools.extend(build_blueprint_tools(self.core))
        if self.config.expose_runtime_tools:
            tools.extend(build_runmode_tools(self.core, self._runmode_job_registry))
            tools.extend(build_ituv_tools(self.core))
            if HAS_MCP_SERVER_SDK and self.config.transport == "stdio":
                from penguin.integrations.mcp.server_tools.dynamic import (
                    build_workflow_tools,
                )

                tools.extend(build_workflow_tools(self.core))
        if self.config.expose_session_tools:
            tools.extend(build_session_tools(self.core))
            selected = self.config.checkpoint_restore_session
            if selected and HAS_MCP_SERVER_SDK and self.config.transport == "stdio":
                from penguin.integrations.mcp.server_tools.restore import (
                    build_restore_tool,
                )
                from penguin.system.session_paths import validate_session_id

                tools.append(
                    build_restore_tool(self.core, validate_session_id(selected))
                )
        return tools

    def _is_allowed(self, tool_name: str) -> bool:
        if (
            tool_name.startswith("penguin_workflow_")
            or tool_name == "penguin_checkpoint_restore"
        ) and tool_name not in self._runtime_tool_map:
            return False
        if any(
            _glob_match(tool_name, pattern) for pattern in self.config.deny_patterns
        ):
            return False
        return any(
            _glob_match(tool_name, pattern) for pattern in self.config.allow_tools
        )

    def _build_tool_handler(self, schema: dict[str, Any]) -> Callable[..., Any]:
        tool_name = schema["name"]
        runtime_tool = self._runtime_tool_map.get(tool_name)
        if runtime_tool is not None and runtime_tool.native_handler is not None:
            return runtime_tool.native_handler
        input_schema = _object_schema(schema.get("input_schema"))
        properties = input_schema.get("properties", {})
        required = set(input_schema.get("required", []))
        param_to_property: dict[str, str] = {}
        preserve_null: set[str] = set()

        async def handler(**kwargs: Any) -> str:
            arguments = {
                param_to_property.get(key, key): value
                for key, value in kwargs.items()
                if value is not _OMITTED and (value is not None or key in preserve_null)
            }
            return self.call_tool(tool_name, arguments)

        handler.__name__ = _safe_identifier(tool_name)
        handler.__doc__ = schema.get("description") or f"Run Penguin tool {tool_name}."
        parameters: list[inspect.Parameter] = []

        for property_name, property_schema in properties.items():
            param_name = _safe_identifier(property_name)
            if param_name in param_to_property:
                param_name = f"{param_name}_{len(param_to_property)}"
            param_to_property[param_name] = property_name
            # FastMCP supplies the declared default for each absent parameter.
            # For nullable fields only, use an identity marker so an explicit
            # null can still clear a value. Keep all other tool defaults intact.
            default = None
            if property_name in required:
                default = inspect.Parameter.empty
                preserve_null.add(param_name)
            elif _allows_null(property_schema):
                default = Field(default_factory=lambda: _OMITTED)
                preserve_null.add(param_name)
            annotation = _python_annotation_for_schema(property_schema)
            if runtime_tool is not None:
                annotation = runtime_tool.argument_types.get(property_name, annotation)
            parameters.append(
                inspect.Parameter(
                    param_name,
                    inspect.Parameter.KEYWORD_ONLY,
                    default=default,
                    annotation=annotation,
                )
            )

        handler.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
            parameters=parameters,
            return_annotation=str,
        )
        return handler


def build_penguin_mcp_server(
    tool_manager: ToolManager,
    *,
    allow_tools: Iterable[str] | None = None,
    deny_patterns: Iterable[str] | None = None,
    name: str = "penguin",
    transport: str = "stdio",
    core: Any = None,
    expose_pm_tools: bool = True,
    expose_blueprint_tools: bool = True,
    expose_runtime_tools: bool = False,
    expose_session_tools: bool = True,
    checkpoint_restore_session: str | None = None,
    expose_resources: bool = True,
    expose_prompts: bool = True,
) -> PenguinMCPServer:
    """Build a configured Penguin MCP server wrapper."""
    return PenguinMCPServer(
        tool_manager,
        PenguinMCPServerConfig(
            name=name,
            transport=transport,
            allow_tools=(
                tuple(allow_tools) if allow_tools is not None else DEFAULT_EXPOSED_TOOLS
            ),
            deny_patterns=(
                tuple(deny_patterns)
                if deny_patterns is not None
                else DEFAULT_DENIED_PATTERNS
            ),
            expose_pm_tools=expose_pm_tools,
            expose_blueprint_tools=expose_blueprint_tools,
            expose_runtime_tools=expose_runtime_tools,
            expose_session_tools=expose_session_tools,
            checkpoint_restore_session=checkpoint_restore_session,
            expose_resources=expose_resources,
            expose_prompts=expose_prompts,
        ),
        core=core,
    )


def _object_schema(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    result = dict(schema)
    if result.get("type") != "object":
        result["type"] = "object"
    if not isinstance(result.get("properties"), dict):
        result["properties"] = {}
    return result


def _allows_null(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return False
    kind = schema.get("type")
    return (
        kind == "null"
        or (isinstance(kind, list) and "null" in kind)
        or any(_allows_null(item) for item in schema.get("anyOf", []))
        or any(_allows_null(item) for item in schema.get("oneOf", []))
    )


def _python_annotation_for_schema(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return Any
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        schema_type = next((item for item in schema_type if item != "null"), None)
    annotation = _JSON_TYPE_TO_PYTHON.get(str(schema_type), Any)
    return annotation | None if _allows_null(schema) else annotation


def _safe_identifier(value: str) -> str:
    cleaned = re.sub(r"\W+", "_", value).strip("_") or "tool"
    if cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if not cleaned.isidentifier():
        cleaned = "tool"
    return cleaned


def _glob_match(value: str, pattern: str) -> bool:
    regex = "^" + re.escape(pattern).replace("\\*", ".*") + "$"
    return re.match(regex, value) is not None


def configure_stdio_logging() -> None:
    """Configure logging for stdio MCP mode without corrupting stdout."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


__all__ = [
    "DEFAULT_DENIED_PATTERNS",
    "DEFAULT_EXPOSED_TOOLS",
    "HAS_MCP_SERVER_SDK",
    "MCPServerUnavailableError",
    "PenguinMCPServer",
    "PenguinMCPServerConfig",
    "build_penguin_mcp_server",
    "configure_stdio_logging",
]
