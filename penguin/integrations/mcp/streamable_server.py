"""Protected, single-operator Streamable HTTP for local file inspection."""

from __future__ import annotations

import hashlib
import hmac
import re
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from starlette.applications import Starlette
    from starlette.types import ASGIApp, Receive, Scope, Send

    from penguin.integrations.mcp.server import (
        PenguinMCPServer,
        PenguinMCPServerConfig,
    )
    from penguin.tools.tool_manager import ToolManager

__all__ = ["create_http_app", "serve_http", "validate_options", "validate_token"]

_HOST = "127.0.0.1"
_FILE_TOOLS = ("read_file", "list_files", "find_file", "grep_search", "analyze_project")


def validate_options(port: int | None, allow_tools: Iterable[str] | None) -> None:
    """Reject an implicit port or an attempt to expand the HTTP catalog."""
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Streamable HTTP requires --port in the range 1024 to 65535")
    if allow_tools is not None:
        allowed = tuple(allow_tools)
        if not allowed or not all(name in _FILE_TOOLS for name in allowed):
            raise ValueError("Allowed HTTP file tools are " + ", ".join(_FILE_TOOLS))


def validate_token(token: str | None) -> str:
    """Require a dedicated bearer secret from the operator, without logging it."""
    if not isinstance(token, str) or not re.fullmatch(
        r"[A-Za-z0-9._~+/-]{32,512}={0,2}", token
    ):
        raise ValueError(
            "Set PENGUIN_MCP_HTTP_TOKEN to a random bearer token "
            "with at least 32 characters."
        )
    return token


def _restricted(config: PenguinMCPServerConfig) -> PenguinMCPServerConfig:
    """A pattern or a caller-supplied deny list cannot opt into extra powers."""
    from penguin.integrations.mcp.server import DEFAULT_DENIED_PATTERNS

    return replace(
        config,
        allow_tools=tuple(name for name in config.allow_tools if name in _FILE_TOOLS),
        deny_patterns=(*DEFAULT_DENIED_PATTERNS, *config.deny_patterns),
        expose_pm_tools=False,
        expose_blueprint_tools=False,
        expose_session_tools=False,
        expose_runtime_tools=False,
        checkpoint_restore_session=None,
        expose_resources=False,
        expose_prompts=False,
    )


class _FileTools:
    """Remove extension tools and pin both search and paths to one active root."""

    def __init__(self, manager: ToolManager) -> None:
        self.manager = manager
        root = getattr(manager, "_file_root", None)
        self.root = Path(root).resolve() if root else None

    def _enabled(self, name: str) -> bool:
        return (
            name in _FILE_TOOLS
            and self.root is not None
            and self.root.is_dir()
            and self.root.resolve() == self.root
            and self.manager._permission_enabled
            and name not in getattr(self.manager, "_declarative_tools", ())
            and self.manager._canonical_tool_name(name) == name
        )

    def get_local_tools(self) -> list[dict[str, Any]]:
        """Expose no conversation selector or upstream MCP catalog."""
        result = []
        for row in self.manager.get_local_tools():
            name = row.get("name")
            if not self._enabled(name):
                continue
            if name == "grep_search":
                row = deepcopy(row)
                row["description"] = "Search files under the selected root."
                row["input_schema"]["properties"].pop("scope", None)
            result.append(row)
        return result

    def execute_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Recheck aliases and permissions on every dispatch, including stale lists."""
        from penguin.integrations.mcp.file_policy import FileInspectionPolicy
        from penguin.security.scoped_paths import restrict_file_reads
        from penguin.system.execution_context import (
            ExecutionContext,
            execution_context_scope,
        )

        if not self._enabled(name) or self.root is None:
            return {"error": "tool_not_exposed"}
        # The SDK materializes omitted optional schema fields as None.
        # Leave those out so the underlying file tool's defaults still apply.
        arguments = {
            key: value for key, value in arguments.items() if value is not None
        }
        if name == "grep_search":
            if arguments.get("scope", "files") != "files":
                return {"error": "files_only"}
            arguments = {**arguments, "scope": "files"}
        directory = str(self.root)
        context = ExecutionContext(
            agent_id="default",
            permission_mode="read_only",
            directory=directory,
            allowed_roots=(directory,),
            subagents_enabled=False,
        )
        with (
            execution_context_scope(context),
            restrict_file_reads(FileInspectionPolicy(self.manager, self.root)),
        ):
            return self.manager.execute_tool(name, arguments)


class _Guard:
    """Authenticate all methods before routing, even SDK error responses."""

    def __init__(self, app: ASGIApp, *, authority: str, digest: bytes) -> None:
        self.app = app
        self.authority = authority
        self.digest = digest

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from starlette.datastructures import Headers
        from starlette.responses import Response

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.getlist("origin")
        if (
            (scope.get("client") or (None,))[0] != _HOST
            or headers.getlist("host") != [self.authority]
            or (origin and origin != [f"http://{self.authority}"])
            or scope.get("query_string")
            or scope.get("scheme") != "http"
        ):
            await Response(status_code=403)(scope, receive, send)
            return
        credentials = headers.getlist("authorization")
        if len(credentials) != 1 or not hmac.compare_digest(
            hashlib.sha256(credentials[0].encode("latin-1")).digest(), self.digest
        ):
            await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                scope, receive, send
            )
            return
        # Do not propagate the bearer token into SDK request contexts.
        clean = [
            (key, value)
            for key, value in scope["headers"]
            if key.lower() != b"authorization"
        ]
        await self.app({**scope, "headers": clean}, receive, send)


def create_http_app(
    owner: PenguinMCPServer, *, port: int, token: str | None
) -> Starlette:
    """Construct the authenticated stateless SDK app without opening a socket."""
    from penguin.integrations.mcp.server import (
        HAS_MCP_SERVER_SDK,
        MCPServerUnavailableError,
    )

    if not HAS_MCP_SERVER_SDK:
        raise MCPServerUnavailableError("Install the Penguin MCP extra for HTTP")
    if owner.config.transport != "streamable-http" or not isinstance(
        owner.tool_manager, _FileTools
    ):
        raise ValueError("Select the streamable-http server transport explicitly")
    validate_options(port, owner.config.allow_tools)
    secret = validate_token(token)
    if not owner.list_exposed_tools():
        raise ValueError(
            "Streamable HTTP needs file tools with permission checks enabled"
        )
    try:
        from mcp.server.transport_security import TransportSecuritySettings

        from penguin.integrations.mcp.server_catalogs import CatalogServer
    except ImportError as exc:
        raise MCPServerUnavailableError(
            "Upgrade the Penguin MCP extra for HTTP"
        ) from exc

    authority = f"{_HOST}:{port}"
    catalog = CatalogServer(
        owner,
        host=_HOST,
        port=port,
        json_response=True,
        stateless_http=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[authority],
            allowed_origins=[f"http://{authority}"],
        ),
    )
    app = catalog.streamable_http_app()
    app.add_middleware(
        _Guard,
        authority=authority,
        digest=hashlib.sha256(f"Bearer {secret}".encode("ascii")).digest(),
    )
    return app


async def serve_http(owner: PenguinMCPServer, *, port: int, token: str | None) -> None:
    """Run a single local server without inherited bind, proxy or log settings."""
    import uvicorn

    app = create_http_app(owner, port=port, token=token)
    config = uvicorn.Config(
        app,
        host=_HOST,
        port=port,
        workers=1,
        proxy_headers=False,
        forwarded_allow_ips="",
        ws="none",
        access_log=False,
        lifespan="on",
        server_header=False,
    )
    await uvicorn.Server(config).serve()
