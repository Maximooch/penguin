"""Trust boundaries for automatically discovered Penguin configuration."""

from __future__ import annotations

import logging
import os
import re
from collections import ChainMap
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from dotenv.variables import Variable, parse_variables

from penguin.config_mcp import filter_project_mcp
from penguin.config_skills import valid_project_scan_path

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
        # Versioned templates such as .env.example remain readable. The
        # built-in path policy denies all other .env.* names independently.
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
        "BROWSER",
        "DBUS_SESSION_BUS_ADDRESS",
        "FORWARDED_ALLOW_IPS",
        "GITHUB_REPOSITORY",
        "GITHUB_TOKEN",
        "GITHUB_WEBHOOK_SECRET",
        "HOME",
        "KEYCHAIN_PATH",
        "LINK_API_KEY",
        "OPENROUTER_BASE_URL",
        "PENGUIN_API_BASE",
        "PENGUIN_A2A_API_KEY",
        "PENGUIN_ALLOW_INSECURE_NO_AUTH",
        "PENGUIN_API_KEYS",
        "PENGUIN_ARCHIVE_PROTECT_COMMANDS",
        "PENGUIN_CACHE_DIR",
        "PENGUIN_CONFIG_PATH",
        "PENGUIN_CWD",
        "PENGUIN_KERNEL_SANDBOX",
        "PENGUIN_LINK_AUTH_REQUIRED",
        "PENGUIN_LOCAL_AUTH_CACHE_DIR",
        "PENGUIN_LOG_CONTEXT_PREVIEWS",
        "PENGUIN_MCP_HTTP_TOKEN",
        "PENGUIN_MCP_SERVERS_JSON",
        "PENGUIN_OPENCODE_DIR",
        "PENGUIN_OPENROUTER_BASE_URL",
        "PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION",
        "PENGUIN_PROJECT_ROOT",
        "PENGUIN_PROVIDER_AUTH_STORE",
        "PENGUIN_PROVIDER_CREDENTIALS_STORE",
        "PENGUIN_PUBLIC_ENDPOINTS",
        "PENGUIN_ROOT",
        "PENGUIN_RUNTIME_EVENT_LEDGER_PATH",
        "PENGUIN_TOOL_ALLOWLIST_JSON",
        "PENGUIN_TOOL_ENVIRONMENT",
        "PENGUIN_TUI_BIN_PATH",
        "PENGUIN_TUI_CACHE_DIR",
        "PENGUIN_WEB_LOG_DIR",
        "PENGUIN_WEB_LOG_FILE",
        "PENGUIN_WORKSPACE",
        "PENGUIN_WRITE_ROOT",
        "PENGUIN_YOLO",
        "PYTHON_DOTENV_DISABLED",
        "USERPROFILE",
        "XDG_CONFIG_HOME",
        "XDG_RUNTIME_DIR",
    }
)
_AUTH_PREFIXES = (
    "KEYRING_",
    "PYTHON_KEYRING_",
    "LINK_INFERENCE_",
    "LINK_INTERNAL_",
    "MODAL_",
    "PENGUIN_AUTH_",
    "PENGUIN_JWT_",
    "PENGUIN_SESSION_",
    "PENGUIN_BROWSER_",
    "PENGUIN_WEB_REDIS_",
    "PENGUIN_WEB_RATE_",
    "PENGUIN_WEB_QUOTA_",
    "GITHUB_APP_",
    "PENGUIN_GITHUB_",
    "BU_",
    "BH_",
    "BROWSER_USE_",
)

# Do not make process credentials available to arbitrary project settings via
# ${...}. Keep ordinary directory references usable in existing .env files.
_PATH_VARIABLES = frozenset({"APPDATA", "HOME", "USERPROFILE", "XDG_CONFIG_HOME"})
_CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:API_?KEYS?|ACCESS_KEY|PRIVATE_KEY|AUTH|JWT|SECRET|PASSWORD|PASSWD|"
    r"TOKEN|CREDENTIALS?)(?:_|$)"
)


def _process_only(key: str) -> bool:
    name = key.upper()
    return name in _PROCESS_ONLY or name.startswith(_AUTH_PREFIXES)


def _can_expand(key: str) -> bool:
    name = key.upper()
    return name in _PATH_VARIABLES or (
        not _process_only(name) and _CREDENTIAL_NAME.search(name) is None
    )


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
    # python-dotenv normally interpolates the process environment and earlier
    # assignments before returning. Filter the source and destination first.
    defaults: dict[str, str] = {}
    available = ChainMap(defaults, os.environ)
    for key, value in dotenv_values(path, interpolate=False).items():
        if value is None or _process_only(key):
            continue
        parts = tuple(parse_variables(value))
        if any(
            isinstance(part, Variable) and not _can_expand(part.name) for part in parts
        ):
            continue
        resolved = "".join(part.resolve(available) for part in parts)
        defaults[key] = resolved
        os.environ.setdefault(key, resolved)


def _user_trust(user: dict[str, Any], section: str, key: str) -> bool:
    """Only a literal boolean true in the user layer opts into project trust."""
    block = user.get(section)
    return isinstance(block, dict) and block.get(key) is True


def _project_workspace(
    path: object, user: dict[str, Any], project_root: Path | None
) -> Path | None:
    """Accept a repository-local workspace only inside the trusted project."""
    if not project_root or not isinstance(path, str) or not path.strip():
        return None
    workspace = user.get("workspace")
    if (
        os.getenv("PENGUIN_WORKSPACE")
        or user.get("workspace_path")
        or (isinstance(workspace, dict) and workspace.get("path"))
    ):
        return None
    project = user.get("project")
    strategy = project.get("root_strategy") if isinstance(project, dict) else None
    override = os.getenv("PENGUIN_PROJECT_ROOT")
    try:
        target = (project_root / Path(path).expanduser()).resolve()
        if not target.is_relative_to(project_root):
            return None
        if override or str(strategy).strip().lower() == "cwd":
            start = override or os.getenv("PENGUIN_CWD") or Path.cwd()
            if not target.is_relative_to(Path(start).expanduser().resolve()):
                return None
        if target.exists() and not target.is_dir():
            return None
    except (ValueError, OSError, RuntimeError):
        return None
    return target


def _restrict_project_roots(
    settings: dict[str, Any], user: dict[str, Any], project_root: Path | None
) -> None:
    """Keep user-selected root settings intact before merging a project layer."""
    settings.pop("workspace_path", None)
    requested = settings.get("workspace")
    mode = settings.get("defaults")
    for section, blocked in (
        ("project", {"root_strategy", "additional_directories"}),
        ("context", {"additional_paths"}),
        ("workspace", {"path"}),
        ("defaults", {"write_root"}),
    ):
        block = settings.pop(section, None)
        if isinstance(block, dict):
            kept = {key: value for key, value in block.items() if key not in blocked}
            if kept:
                settings[section] = kept
    if not isinstance(requested, dict):
        return
    workspace = _project_workspace(requested.get("path"), user, project_root)
    if workspace is None:
        return
    settings.setdefault("workspace", {})["path"] = str(workspace)
    defaults = user.get("defaults")
    if (
        isinstance(mode, dict)
        and str(mode.get("write_root")).strip().lower() == "workspace"
        and not (isinstance(defaults, dict) and defaults.get("write_root"))
    ):
        settings.setdefault("defaults", {})["write_root"] = "workspace"


def project_settings(
    data: dict[str, Any],
    user: dict[str, Any],
    *,
    project_root: Path | None = None,
    operator_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remove authority a repository cannot grant itself before merging YAML.

    Apply independently to both checked-in and local project files. A project
    cannot use the first layer to opt into commands in the second layer.
    """
    settings = data.copy()
    # Only user settings can enable diagnostics or choose where logs are written.
    diagnostics = settings.pop("diagnostics", None)
    if isinstance(diagnostics, dict) and diagnostics.get("enabled") is False:
        settings["diagnostics"] = {"enabled": False}
    _restrict_project_roots(settings, user, project_root)
    context = settings.get("context")
    if isinstance(context, dict):
        # Only operator settings may opt into background reads or model calls.
        for key in ("autoload_project_docs", "load_from_project"):
            if context.get(key) is not False:
                context.pop(key, None)
        project_context = context.pop("project_context", None)
        if (
            isinstance(project_context, dict)
            and project_context.get("retrieval") == "off"
        ):
            context["project_context"] = {"retrieval": "off"}
        summary = context.pop("summarize", None)
        if isinstance(summary, dict) and summary.get("enabled") is False:
            context["summarize"] = {"enabled": False}
    filter_project_mcp(settings, user, operator_override)

    # Browser endpoints, identities and ownership files are operator settings.
    # A project may opt out but cannot redirect an authenticated Chrome session.
    browser = settings.pop("browser", None)
    if browser is False or (
        isinstance(browser, dict) and browser.get("backend") == "disabled"
    ):
        settings["browser"] = {"backend": "disabled"}

    # A repository must not label its own files as user or bundled skills.
    skills = settings.pop("skills", None)
    if skills is False:
        settings["skills"] = {"enabled": False}
    elif isinstance(skills, dict):
        allowed: dict[str, Any] = {}
        if skills.get("enabled") is False:
            allowed["enabled"] = False
        paths = skills.get("scan_paths")
        if (
            _user_trust(user, "skills", "trust_project_skills")
            and isinstance(paths, dict)
            and isinstance(paths.get("project"), list)
        ):
            selected = [
                path for path in paths["project"][:64] if valid_project_scan_path(path)
            ]
            if len(selected) != len(paths["project"]):
                logger.warning("Ignoring unsafe project skill scan paths")
            allowed["scan_paths"] = {"project": selected}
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
    # Project files can opt out of memory but cannot switch providers, redirect
    # a private store, start embedding downloads or override a user opt-out.
    memory = settings.pop("memory", {})
    if memory is False or (
        isinstance(memory, dict) and memory.get("enabled") is False
    ):
        settings["memory"] = {"enabled": False}
    tools = settings.get("tools")
    if isinstance(tools, dict):
        settings["tools"] = {
            key: value
            for key, value in tools.items()
            if key not in {"allow_memory_tools", "enabled"} or value is False
        }
    return settings
