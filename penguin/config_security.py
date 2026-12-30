"""Trust boundaries for automatically discovered Penguin configuration."""

from __future__ import annotations

import logging
import os
from typing import Any

from dotenv import dotenv_values

__all__ = [
    "DEFAULT_RESTRICTIONS",
    "load_env_defaults",
    "project_settings",
    "security_enabled",
]

logger = logging.getLogger(__name__)

DEFAULT_RESTRICTIONS = {
    "denied_paths": (
        ".env",
        ".env.*",
        "**/*.pem",
        "**/*.key",
        "**/*secret*",
        "**/*credential*",
    ),
    "require_approval": ("filesystem.delete", "git.push", "git.force"),
}

# Neither a project .env nor an automatically loaded user .env may opt into
# YOLO or redirect a later config lookup to a file under project control.
_PROCESS_ONLY = frozenset(
    {
        "APPDATA",
        "HOME",
        "LINK_API_KEY",
        "PENGUIN_A2A_API_KEY",
        "PENGUIN_ALLOW_INSECURE_NO_AUTH",
        "PENGUIN_API_KEYS",
        "PENGUIN_CONFIG_PATH",
        "PENGUIN_CWD",
        "PENGUIN_LINK_AUTH_REQUIRED",
        "PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION",
        "PENGUIN_PROJECT_ROOT",
        "PENGUIN_PUBLIC_ENDPOINTS",
        "PENGUIN_ROOT",
        "PENGUIN_WORKSPACE",
        "PENGUIN_YOLO",
        "USERPROFILE",
        "XDG_CONFIG_HOME",
    }
)
_AUTH_PREFIXES = ("PENGUIN_AUTH_", "PENGUIN_JWT_", "PENGUIN_SESSION_")


def security_enabled() -> bool:
    """Resolve the initial permission state exclusively from the process."""
    return os.environ.get("PENGUIN_YOLO", "").lower() not in {"1", "true", "yes"}


def load_env_defaults(path: str) -> None:
    """Fill missing environment values without installing security overrides."""
    if os.getenv("PYTHON_DOTENV_DISABLED", "").lower() in {
        "1",
        "true",
        "t",
        "yes",
        "y",
    }:
        return
    for key, value in dotenv_values(path).items():
        name = key.upper()
        if name in _PROCESS_ONLY or name.startswith(_AUTH_PREFIXES):
            continue
        if value is not None:
            os.environ.setdefault(key, value)


def _user_trust(user: dict[str, Any], section: str, key: str) -> bool:
    """Only a literal boolean true in the user layer opts into project trust."""
    block = user.get(section)
    return isinstance(block, dict) and block.get(key) is True


def project_settings(data: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Remove authority a repository cannot grant itself before merging YAML.

    Apply independently to both checked-in and local project files. A project
    cannot use the first layer to opt into commands in the second layer.
    """
    settings = data.copy()
    if _user_trust(user, "mcp", "trust_project_mcp"):
        mcp = settings.get("mcp")
        if isinstance(mcp, dict):
            settings["mcp"] = {
                key: value for key, value in mcp.items() if key != "trust_project_mcp"
            }
    else:
        for key in ("mcp", "mcpServers", "mcp_servers"):
            if key in settings:
                del settings[key]
                logger.warning("Ignoring project %s without user MCP trust", key)

    # A repository must not label its own files as user or bundled skills.
    skills = settings.pop("skills", None)
    if isinstance(skills, dict):
        allowed: dict[str, Any] = {}
        if skills.get("enabled") is False:
            allowed["enabled"] = False
        paths = skills.get("scan_paths")
        if (
            _user_trust(user, "skills", "trust_project_skills")
            and isinstance(paths, dict)
            and isinstance(paths.get("project"), list)
        ):
            allowed["scan_paths"] = {"project": paths["project"]}
        if allowed:
            settings["skills"] = allowed

    # Projects may narrow permissions. Only trusted layers can widen them.
    security = settings.pop("security", None)
    if isinstance(security, dict):
        restrictions: dict[str, Any] = {}
        for key in DEFAULT_RESTRICTIONS:
            values = security.get(key)
            if isinstance(values, list) and values:
                restrictions[key] = [item for item in values if isinstance(item, str)]
        if security.get("mode") == "read_only":
            restrictions["mode"] = "read_only"
        if restrictions:
            settings["security"] = restrictions
    return settings
