"""Configuration parsing for Penguin MCP client integrations."""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Union

from penguin.integrations.mcp.approval import approval_mode
from penguin.integrations.mcp.oauth_config import OAuthConfig, https_endpoint

ServerEntries = Union[Mapping[str, Any], list[Any]]


@dataclass(frozen=True)
class MCPServerConfig:
    """Configuration for one MCP server."""

    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    transport: str = "stdio"
    url: str | None = None
    bearer_token_env_var: str | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    env_http_headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    startup_timeout_sec: float = 10.0
    tool_timeout_sec: float = 60.0
    enabled_tools: set[str] | None = None
    disabled_tools: set[str] = field(default_factory=set)
    output_token_limit: int | None = None
    default_tools_approval_mode: str = "auto"
    oauth: OAuthConfig | None = None

    def __post_init__(self) -> None:
        """Apply the same mode validation to native and YAML configuration."""
        approval_mode(self.default_tools_approval_mode)
        if self.oauth is not None:
            if (
                not isinstance(self.oauth, OAuthConfig)
                or self.transport != "streamable_http"
                or self.bearer_token_env_var
                or self.http_headers
                or self.env_http_headers
                or self.command
                or self.args
                or self.env
                or self.cwd
            ):
                raise ValueError(
                    "MCP OAuth requires Streamable HTTP without other credentials"
                )
            https_endpoint(self.url)

    @classmethod
    def from_mapping(cls, name: str, data: Mapping[str, Any]) -> MCPServerConfig:
        """Build server config from dict-style config."""
        transport = str(data.get("transport") or data.get("type") or "stdio")
        if transport not in {"stdio", "streamable_http", "sse"}:
            raise ValueError(
                f"MCP server '{name}' has unsupported transport '{transport}'"
            )
        args = data.get("args") or []
        if isinstance(args, str):
            args = [args]

        env = _parse_env(data.get("env") or {})
        http_headers = _parse_env(data.get("http_headers") or data.get("httpHeaders") or {})
        env_http_headers = _parse_env_header_map(
            data.get("env_http_headers") or data.get("envHttpHeaders") or {}
        )
        enabled_tools = _parse_optional_tool_set(
            data.get("enabled_tools", data.get("enabledTools"))
        )
        disabled_tools = _parse_tool_set(
            data.get("disabled_tools") or data.get("disabledTools") or []
        )

        command = data.get("command")
        url = data.get("url")
        if transport == "stdio" and not command:
            raise ValueError(f"MCP server '{name}' is missing required command")
        if transport != "stdio" and not url:
            raise ValueError(f"MCP server '{name}' is missing required url")

        cwd = data.get("cwd")
        cwd_value = (
            str(Path(cwd).expanduser())
            if isinstance(cwd, str) and cwd
            else None
        )

        return cls(
            name=str(data.get("name") or name),
            command=str(command or ""),
            args=[str(arg) for arg in args],
            env=env,
            cwd=cwd_value,
            transport=transport,
            url=str(url) if url else None,
            bearer_token_env_var=(
                str(data.get("bearer_token_env_var") or data.get("bearerTokenEnvVar"))
                if data.get("bearer_token_env_var") or data.get("bearerTokenEnvVar")
                else None
            ),
            http_headers=http_headers,
            env_http_headers=env_http_headers,
            oauth=OAuthConfig.parse(data.get("oauth")),
            enabled=_parse_bool(data.get("enabled"), default=True),
            startup_timeout_sec=float(
                data.get("startup_timeout_sec", data.get("startupTimeoutSec", 10.0))
            ),
            tool_timeout_sec=float(
                data.get("tool_timeout_sec", data.get("toolTimeoutSec", 60.0))
            ),
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
            default_tools_approval_mode=approval_mode(
                data.get(
                    "default_tools_approval_mode",
                    data.get("defaultToolsApprovalMode", "auto"),
                )
            ),
            output_token_limit=_parse_optional_int(
                data.get("output_token_limit")
                or data.get("outputTokenLimit")
                or data.get("max_output_chars")
                or data.get("maxOutputChars")
            ),
        )

    @property
    def resolved_http_headers(self) -> dict[str, str]:
        """Return HTTP headers with env-backed secrets resolved at call time."""
        headers = dict(self.http_headers)
        for header_name, env_var in self.env_http_headers.items():
            value = os.environ.get(env_var)
            if value:
                headers[header_name] = value
        if self.bearer_token_env_var:
            token = os.environ.get(self.bearer_token_env_var)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    def allows_tool(self, tool_name: str) -> bool:
        """Return whether this config allows a raw MCP tool name."""
        if self.default_tools_approval_mode == "deny":
            return False
        if self.enabled_tools is not None and not _matches_any_tool_pattern(
            tool_name,
            self.enabled_tools,
        ):
            return False
        return not _matches_any_tool_pattern(tool_name, self.disabled_tools)


def _parse_env(raw_env: Any) -> dict[str, str]:
    env: dict[str, str] = {}
    if not isinstance(raw_env, Mapping):
        return env
    for key, value in raw_env.items():
        if isinstance(value, str) and value.startswith("$"):
            env[str(key)] = os.environ.get(value[1:], "")
        else:
            env[str(key)] = str(value)
    return env


def _parse_env_header_map(raw_env: Any) -> dict[str, str]:
    if not isinstance(raw_env, Mapping):
        return {}
    return {str(key): str(value) for key, value in raw_env.items()}


def _parse_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y"}:
            return True
        if normalized in {"false", "0", "no", "n"}:
            return False
    return bool(value)


def _matches_any_tool_pattern(tool_name: str, patterns: set[str]) -> bool:
    return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in patterns)


def _parse_optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_tool_set(value: Any) -> set[str]:
    return {str(item) for item in value} if isinstance(value, list) else set()


def _parse_optional_tool_set(value: Any) -> set[str] | None:
    return _parse_tool_set(value) if isinstance(value, list) else None


def _server_entries_from_root(root: Mapping[str, Any]) -> tuple[ServerEntries, bool]:
    """Return MCP server entries and whether MCP is explicitly enabled."""
    mcp_config = root.get("mcp", {}) if isinstance(root, Mapping) else {}
    if isinstance(mcp_config, Mapping):
        servers = mcp_config.get("servers") or mcp_config.get("mcpServers") or {}
        enabled = _parse_bool(mcp_config.get("enabled"), default=bool(servers))
        if servers:
            return servers, enabled

    # Compatibility with Claude/Codex-style top-level maps.
    for key in ("mcpServers", "mcp_servers"):
        servers = root.get(key)
        if servers:
            return servers, True
    return {}, False


def load_mcp_server_configs(config: Mapping[str, Any] | None) -> list[MCPServerConfig]:
    """Load enabled MCP server configs from Penguin config data."""
    root = config or {}
    if not isinstance(root, Mapping):
        return []

    servers, enabled = _server_entries_from_root(root)
    if not enabled:
        return []

    parsed: list[MCPServerConfig] = []
    if isinstance(servers, Mapping):
        for name, data in servers.items():
            if not isinstance(data, Mapping):
                continue
            server = MCPServerConfig.from_mapping(str(name), data)
            if server.enabled and server.default_tools_approval_mode != "deny":
                parsed.append(server)
    elif isinstance(servers, list):
        for index, data in enumerate(servers):
            if not isinstance(data, Mapping):
                continue
            name = str(data.get("name") or f"server_{index + 1}")
            server = MCPServerConfig.from_mapping(name, data)
            if server.enabled and server.default_tools_approval_mode != "deny":
                parsed.append(server)
    if len({server.name for server in parsed}) != len(parsed):
        raise ValueError("Duplicate MCP server name")
    return parsed


__all__ = ["MCPServerConfig", "load_mcp_server_configs"]
