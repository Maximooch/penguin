"""Restrict project-provided MCP definitions before merging configuration."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

__all__ = ["filter_project_mcp", "normalize_mcp_settings"]

logger = logging.getLogger(__name__)

_TOP_LEVEL = ("mcpServers", "mcp_servers")
_REMOTE_FIELDS = frozenset(
    {
        "name",
        "transport",
        "type",
        "url",
        "enabled",
        "startup_timeout_sec",
        "startupTimeoutSec",
        "tool_timeout_sec",
        "toolTimeoutSec",
        "enabled_tools",
        "enabledTools",
        "disabled_tools",
        "disabledTools",
        "output_token_limit",
        "outputTokenLimit",
        "max_output_chars",
        "maxOutputChars",
        "default_tools_approval_mode",
        "defaultToolsApprovalMode",
    }
)


def _section(data: dict[str, Any]) -> dict[str, Any]:
    section = data.get("mcp")
    return section if isinstance(section, dict) else {}


def normalize_mcp_settings(data: dict[str, Any]) -> dict[str, Any]:
    """Give all supported YAML formats the same merge and protection rules."""
    section = _section(data)
    entries = (
        section.get("servers")
        or section.get("mcpServers")
        or data.get("mcpServers")
        or data.get("mcp_servers")
    )
    if not isinstance(entries, (list, dict)):
        return data
    if isinstance(entries, list):
        entries = {
            str(entry.get("name") or f"server_{index + 1}"): entry
            for index, entry in enumerate(entries)
            if isinstance(entry, dict)
        }
    return {**data, "mcp": {**section, "servers": entries}}


def _reserved(data: dict[str, Any]) -> set[str]:
    """Reserve operator keys and aliases before recursive YAML merging."""
    entries = _section(normalize_mcp_settings(data)).get("servers")
    if not isinstance(entries, dict):
        return set()
    return set(map(str, entries)) | {
        str(item["name"])
        for item in entries.values()
        if isinstance(item, dict) and item.get("name")
    }


def _credential_free_endpoint(value: object) -> bool:
    if not isinstance(value, str) or "\\" in value or any(ord(c) < 33 for c in value):
        return False
    try:
        endpoint = urlsplit(value)
        if not endpoint.hostname or endpoint.port == 0:
            return False
    except ValueError:
        return False
    return (
        (
            endpoint.scheme == "https"
            or (
                endpoint.scheme == "http"
                and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
        and endpoint.username is None
        and endpoint.password is None
        and not endpoint.query
        and not endpoint.fragment
    )


def filter_project_mcp(
    settings: dict[str, Any], user: dict[str, Any], override: dict[str, Any] | None
) -> None:
    """Keep project trust local unless the user separately permits remote hosts."""
    declared = settings.pop("mcp", None)
    project = declared if isinstance(declared, dict) else {}
    aliases = {key: settings.pop(key) for key in _TOP_LEVEL if key in settings}
    if not project and not aliases:
        return
    trusted = _section(user)
    if trusted.get("trust_project_mcp") is not True:
        logger.warning("Ignoring project MCP servers without user MCP trust")
        return
    if trusted.get("enabled") is False or project.get("enabled", True) is not True:
        return
    remote = trusted.get("trust_project_remote_mcp") is True
    reserved = _reserved(user) | _reserved(override or {})

    def accept(name: str, entry: object) -> bool:
        if not isinstance(entry, dict):
            return False
        if name in reserved or str(entry.get("name") or name) in reserved:
            logger.warning("Ignoring project override of an operator MCP server")
            return False
        kind = entry.get("transport") or entry.get("type") or "stdio"
        if kind == "stdio":
            # Reject fragments that might become authenticated HTTP definitions
            # when merged with a different project layer.
            return bool(entry.get("command")) and not any(
                key in entry
                for key in (
                    "url",
                    "oauth",
                    "auth",
                    "http_headers",
                    "httpHeaders",
                    "env_http_headers",
                    "envHttpHeaders",
                    "bearer_token_env_var",
                    "bearerTokenEnvVar",
                )
            )
        if (
            remote
            and kind in ("sse", "streamable_http")
            and set(entry) <= _REMOTE_FIELDS
            and _credential_free_endpoint(entry.get("url"))
        ):
            return True
        logger.warning("Ignoring untrusted or credential-bearing remote project MCP")
        return False

    combined = normalize_mcp_settings({"mcp": project, **aliases})
    entries = _section(combined).get("servers")
    if isinstance(entries, dict):
        selected = {k: v for k, v in entries.items() if accept(str(k), v)}
        if selected:
            settings["mcp"] = {"servers": selected}
