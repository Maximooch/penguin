"""MCP identities and additional approval requirements for discovered tools."""

from __future__ import annotations

import hmac
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

__all__ = ["MCPApproval", "approval_arguments", "approval_mode", "risk_label"]

_MODES = frozenset({"auto", "prompt", "writes", "approve", "deny"})
_SAFE_LABEL = re.compile(r"[a-zA-Z0-9_. -]{1,100}")


def approval_mode(value: object) -> str:
    """Never interpret an unknown mode as implicit consent."""
    if not isinstance(value, str) or value not in _MODES:
        raise ValueError(
            "default_tools_approval_mode must be auto, prompt, writes, approve or deny"
        )
    return value


def _hint(annotations: Any, name: str) -> Any:
    if isinstance(annotations, dict):
        return annotations.get(name)
    return getattr(annotations, name, None)


def risk_label(server: str, tool: str, annotations: Any) -> str:
    """Hints can add context to a prompt, never replace local policy checks."""
    if _hint(annotations, "destructiveHint") is True:
        return "destructive"
    if re.search("browser|chrome|playwright|puppeteer", f"{server} {tool}", re.I):
        return "browser"
    if _hint(annotations, "readOnlyHint") is True:
        return "read_only_hint"
    if _hint(annotations, "readOnlyHint") is False:
        return "may_write"
    return "unknown"


def _label(value: str) -> str:
    return value if _SAFE_LABEL.fullmatch(value) else "(nonstandard name)"


def approval_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Show operation labels and field names without copying opaque values."""
    labels: dict[str, Any] = {}
    for name, value in arguments.items():
        if len(labels) >= 32:
            labels["…"] = "(more arguments)"
            break
        show = name in {"action", "method", "mode", "operation", "verb"}
        labels[_label(str(name))] = (
            _label(value) if show and isinstance(value, str) else "(value omitted)"
        )
    return labels


@dataclass(frozen=True, slots=True)
class MCPApproval:
    """A single catalog entry. Replacing the definition invalidates old grants."""

    server: str
    raw_name: str
    transport: str
    mode: str
    risk: str
    _key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)

    @property
    def prompt(self) -> bool:
        """Determine whether the server itself requires independent consent."""
        return self.mode == "prompt" or (
            self.mode == "writes" and self.risk != "read_only_hint"
        )

    def labels(self) -> dict[str, Any]:
        """Return bounded identity and risk information with no connection details."""
        return {
            "server": _label(self.server),
            "tool": _label(self.raw_name),
            "transport": self.transport,
            "approval_mode": self.mode,
            "risk": self.risk,
            "requires_prompt": self.prompt,
        }

    def reason(self) -> str:
        """Describe the external side effect for approval clients using text only."""
        return (
            f"MCP server {_label(self.server)} ({self.transport}), "
            f"tool {_label(self.raw_name)}, risk {self.risk}, policy {self.mode}."
        )

    def resource(self, arguments: dict[str, Any]) -> str:
        """Bind remembered approvals to one definition and argument set."""
        encoded = json.dumps(arguments, sort_keys=True, allow_nan=False).encode()
        digest = hmac.digest(self._key, encoded, "sha256").hex()
        return f"mcp/{_label(self.server)}/{_label(self.raw_name)}/{digest}"
