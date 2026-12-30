"""Configuration schemas shared by the loader and public Python API."""

from __future__ import annotations

import logging
import os
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.config_browser import BrowserConfig, BrowserHarnessConfig
from penguin.config_context import ContextPolicy
from penguin.config_memory import memory_settings, tool_settings
from penguin.config_security import DEFAULT_RESTRICTIONS, security_enabled
from penguin.config_skills import SkillsConfig

if TYPE_CHECKING:
    from penguin.security.agent_permissions import AgentPermissionConfig

__all__ = [
    "DEFAULT_DIAGNOSTIC_CONTEXT_TOKENS",
    "APIConfig",
    "AgentModelSettings",
    "AgentPersonaConfig",
    "AuditConfig",
    "BrowserConfig",
    "BrowserHarnessConfig",
    "Config",
    "DiagnosticsConfig",
    "OutputConfig",
    "SecurityConfig",
    "SkillsConfig",
]

logger = logging.getLogger(__name__)
DEFAULT_DIAGNOSTIC_CONTEXT_TOKENS = 400_000


def _default_workspace() -> Path:
    from penguin.config import WORKSPACE_PATH

    return Path(WORKSPACE_PATH)


def _enabled(value: Any) -> bool:
    """Treat common quoted YAML false values as false."""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


@dataclass
class OutputConfig:
    """Reply presentation settings."""

    prompt_style: str = "steps_final"
    show_tool_results: bool = True

    @classmethod
    def from_dict(cls, data: object) -> OutputConfig:
        """Normalize legacy string options without sharing mutable state."""
        values = data if isinstance(data, dict) else {}
        return cls(
            prompt_style=str(values.get("prompt_style") or "").strip() or "steps_final",
            show_tool_results=_enabled(values.get("show_tool_results", True)),
        )


@dataclass
class DiagnosticsConfig:
    """Diagnostic reporting settings independent of model request budgets."""

    enabled: bool = False
    max_context_tokens: int = DEFAULT_DIAGNOSTIC_CONTEXT_TOKENS
    log_to_file: bool = False
    log_path: Path | None = None

    def __post_init__(self) -> None:
        if type(self.max_context_tokens) is not int or self.max_context_tokens <= 0:
            raise ValueError(
                "diagnostics.max_context_tokens must be a positive integer"
            )

    @classmethod
    def from_dict(cls, data: object) -> DiagnosticsConfig:
        """Use the same fallback for absent, empty and null sections."""
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("diagnostics must be a mapping")
        tokens = data.get("max_context_tokens")
        if tokens is None:
            tokens = DEFAULT_DIAGNOSTIC_CONTEXT_TOKENS
        if isinstance(tokens, str) and tokens.strip().isdecimal():
            tokens = int(tokens.strip())
        return cls(
            enabled=_enabled(data.get("enabled", False)),
            max_context_tokens=tokens,
            log_to_file=_enabled(data.get("log_to_file", False)),
            log_path=Path(data["log_path"]) if data.get("log_path") else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize a diagnostic section for dictionary consumers."""
        return {
            "enabled": self.enabled,
            "max_context_tokens": self.max_context_tokens,
            "log_to_file": self.log_to_file,
            "log_path": str(self.log_path) if self.log_path else None,
        }


@dataclass
class AuditConfig:
    """Configuration for permission audit logging.

    Controls what permission checks are logged and where.

    Verbosity levels per category:
    - "off": No logging for this category
    - "deny_only": Only log DENY results
    - "ask_and_deny": Log ASK and DENY results
    - "all": Log all permission checks (ALLOW, ASK, DENY)

    Example config:
        ```yaml
        security:
          audit:
            enabled: true
            log_file: ".penguin/permission_audit.log"
            categories:
              filesystem: all
              process: deny_only
              network: off
        ```
    """

    # Enable/disable audit logging
    enabled: bool = field(default=True)
    # Log file path (relative to workspace or absolute)
    log_file: str = field(default=".penguin/permission_audit.log")
    # Per-category verbosity settings
    categories: dict[str, str] = field(
        default_factory=lambda: {
            "filesystem": "all",
            "process": "ask_and_deny",
            "network": "deny_only",
            "git": "ask_and_deny",
            "memory": "off",
        }
    )
    # Maximum number of entries to keep in memory (for API queries)
    max_memory_entries: int = field(default=1000)
    # Include full context in logs (may contain sensitive data)
    include_context: bool = field(default=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuditConfig:
        """Create from config dictionary."""
        if not isinstance(data, dict):
            return cls()

        # Validate categories is a dict before converting
        default_categories = {
            "filesystem": "all",
            "process": "ask_and_deny",
            "network": "deny_only",
            "git": "ask_and_deny",
            "memory": "off",
        }
        categories_raw = data.get("categories", default_categories)
        categories = (
            dict(categories_raw)
            if isinstance(categories_raw, dict)
            else default_categories
        )

        return cls(
            enabled=data.get("enabled", True),
            log_file=data.get("log_file", ".penguin/permission_audit.log"),
            categories=categories,
            max_memory_entries=data.get("max_memory_entries", 1000),
            include_context=data.get("include_context", False),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "enabled": self.enabled,
            "log_file": self.log_file,
            "categories": dict(self.categories),
            "max_memory_entries": self.max_memory_entries,
            "include_context": self.include_context,
        }

    def should_log(self, category: str, result: str) -> bool:
        """Check if a permission check should be logged.

        Args:
            category: Operation category (e.g., "filesystem", "process")
            result: Permission result ("allow", "ask", "deny")

        Returns:
            True if this check should be logged
        """
        if not self.enabled:
            return False

        verbosity = self.categories.get(category, "deny_only")

        if verbosity == "off":
            return False
        elif verbosity == "deny_only":
            return result == "deny"
        elif verbosity == "ask_and_deny":
            return result in ("ask", "deny")
        elif verbosity == "all":
            return True
        else:
            # Unknown verbosity, default to deny_only
            return result == "deny"


@dataclass
class SecurityConfig:
    """Security and permission configuration.

    Controls permission enforcement for tool operations.
    Lists (allowed_paths, denied_paths, require_approval) are merged
    additively from project configs.
    """

    # Permission mode: read_only | workspace | full
    mode: str = field(default="workspace")
    # Additional paths to allow (glob patterns)
    allowed_paths: list[str] = field(default_factory=list)
    # Paths to always deny (glob patterns)
    denied_paths: list[str] = field(
        default_factory=lambda: list(DEFAULT_RESTRICTIONS["denied_paths"])
    )
    # Operations requiring user approval
    require_approval: list[str] = field(
        default_factory=lambda: list(DEFAULT_RESTRICTIONS["require_approval"])
    )
    # Effective startup state. YAML cannot disable checks.
    enabled: bool = field(default_factory=security_enabled)
    # Audit logging configuration
    audit: AuditConfig = field(default_factory=AuditConfig)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SecurityConfig:
        """Create from config dictionary."""
        return cls(
            mode=data.get("mode", "workspace"),
            allowed_paths=list(data.get("allowed_paths", [])),
            denied_paths=list(
                data.get("denied_paths", DEFAULT_RESTRICTIONS["denied_paths"])
            ),
            require_approval=list(
                data.get("require_approval", DEFAULT_RESTRICTIONS["require_approval"])
            ),
            enabled=security_enabled(),
            audit=AuditConfig.from_dict(data.get("audit", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "mode": self.mode,
            "allowed_paths": list(self.allowed_paths),
            "denied_paths": list(self.denied_paths),
            "require_approval": list(self.require_approval),
            "enabled": self.enabled,
            "audit": self.audit.to_dict(),
        }

    def merge_additive(self, other: SecurityConfig) -> SecurityConfig:
        """Merge another SecurityConfig additively.

        Lists are combined (deduplicated), mode is NOT changed.
        This allows project configs to add paths without escalating mode.
        """
        return SecurityConfig(
            mode=self.mode,  # Keep original mode (no escalation)
            allowed_paths=list(dict.fromkeys(self.allowed_paths + other.allowed_paths)),
            denied_paths=list(dict.fromkeys(self.denied_paths + other.denied_paths)),
            require_approval=list(
                dict.fromkeys(self.require_approval + other.require_approval)
            ),
            enabled=self.enabled,  # Keep original enabled state
            audit=self.audit,  # Keep original audit config
        )


@dataclass
class AgentModelSettings:
    """Model override declaration for an agent persona."""

    id: str | None = None
    model: str | None = None
    provider: str | None = None
    client_preference: str | None = None
    api_base: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    streaming_enabled: bool | None = None
    vision_enabled: bool | None = None
    use_assistants_api: bool | None = None
    service_tier: str | None = None
    reasoning: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentModelSettings:
        """Create settings from raw config dictionary."""

        return cls(
            id=data.get("id") or data.get("name"),
            model=data.get("model"),
            provider=data.get("provider"),
            client_preference=data.get("client_preference"),
            api_base=data.get("api_base"),
            temperature=data.get("temperature"),
            max_output_tokens=data.get("max_output_tokens", data.get("max_tokens")),
            streaming_enabled=data.get("streaming_enabled"),
            vision_enabled=data.get("vision_enabled"),
            use_assistants_api=data.get("use_assistants_api"),
            service_tier=data.get("service_tier"),
            reasoning=dict(data.get("reasoning", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a serialisable copy of the settings."""

        payload: dict[str, Any] = {
            "id": self.id,
            "model": self.model,
            "provider": self.provider,
            "client_preference": self.client_preference,
            "api_base": self.api_base,
            "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
            "streaming_enabled": self.streaming_enabled,
            "vision_enabled": self.vision_enabled,
            "use_assistants_api": self.use_assistants_api,
            "service_tier": self.service_tier,
        }
        if self.reasoning:
            payload["reasoning"] = dict(self.reasoning)
        return {k: v for k, v in payload.items() if v is not None}


@dataclass
class AgentPersonaConfig:
    """Declarative configuration for a reusable agent persona.

    `permissions` restricts operations and paths. `default_tools` restricts
    tool names. When both are set, both must allow a tool call.

    Example config:
        ```yaml
        agents:
          analyzer:
            description: "Read-only code analyzer"
            permissions:
              mode: read_only
              operations: [filesystem.read, memory.read]
              allowed_paths: ["src/", "tests/"]
          implementer:
            permissions:
              operations: [filesystem.read, filesystem.write, process.execute]
              denied_paths: ["**/.env*"]
        ```
    """

    name: str
    description: str | None = None
    system_prompt: str | None = None
    model: AgentModelSettings | None = None
    # None inherits the parent's tools while [] permits no tools.
    default_tools: list[str] | None = None
    # New: unified permission config (operations, paths, mode)
    permissions: dict[str, Any] | None = None
    share_session_with: str | None = None
    share_context_window_with: str | None = None
    shared_context_window_max_tokens: int | None = None
    model_output_max_tokens: int | None = None
    activate_by_default: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> AgentPersonaConfig:
        """Build a persona config from raw configuration data."""

        model_block = data.get("model") or {}
        model_settings = None
        if isinstance(model_block, dict) and model_block:
            model_settings = AgentModelSettings.from_dict(model_block)

        tools_block = data.get("default_tools")
        if tools_block is None:
            tools_block = data.get("tools")
        default_tools = list(tools_block) if isinstance(tools_block, list) else None

        # Parse permissions block
        permissions_block = data.get("permissions")
        permissions = None
        if isinstance(permissions_block, dict):
            permissions = dict(permissions_block)
        elif isinstance(permissions_block, list):
            # Short form: just a list of operations
            permissions = {"operations": list(permissions_block)}

        return cls(
            name=name,
            description=data.get("description"),
            system_prompt=data.get("system_prompt"),
            model=model_settings,
            default_tools=default_tools,
            permissions=permissions,
            share_session_with=data.get("share_session_with"),
            share_context_window_with=data.get("share_context_window_with"),
            shared_context_window_max_tokens=data.get(
                "shared_context_window_max_tokens", data.get("shared_cw_max_tokens")
            ),
            model_output_max_tokens=data.get(
                "model_output_max_tokens", data.get("model_max_tokens")
            ),
            activate_by_default=bool(
                data.get("activate") or data.get("activate_by_default", False)
            ),
            metadata=dict(data.get("metadata", {})),
        )

    def get_permission_config(self) -> AgentPermissionConfig | None:
        """Get the AgentPermissionConfig for this persona.

        Lazily imports from security module to avoid circular imports.
        Returns None if no permissions configured.
        """
        if self.permissions is None:
            return None

        try:
            from penguin.security.agent_permissions import AgentPermissionConfig

            return AgentPermissionConfig.from_dict(self.permissions)
        except ImportError:
            logger.warning("Security module not available, skipping permission config")
            return None

    def to_dict(self) -> dict[str, Any]:
        """Return a serialisable mapping representing the persona."""

        payload: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "system_prompt": self.system_prompt,
            "default_tools": (
                list(self.default_tools) if self.default_tools is not None else None
            ),
            "permissions": dict(self.permissions) if self.permissions else None,
            "share_session_with": self.share_session_with,
            "share_context_window_with": self.share_context_window_with,
            "shared_context_window_max_tokens": self.shared_context_window_max_tokens,
            "model_output_max_tokens": self.model_output_max_tokens,
            "activate": self.activate_by_default,
            "metadata": dict(self.metadata) if self.metadata else None,
        }
        if self.model:
            payload["model"] = self.model.to_dict()
        return {k: v for k, v in payload.items() if v is not None}


@dataclass
class APIConfig:
    base_url: str | None = None

    @classmethod
    def from_dict(cls, data: object) -> APIConfig:
        """Read the optional application API base URL."""
        return cls(base_url=data.get("base_url") if isinstance(data, dict) else None)


@dataclass
class Config:
    """Resolved Penguin settings with independent, typed sections."""

    model_config: Any = None  # Will be set in load_config
    api: APIConfig = field(default_factory=APIConfig)
    workspace_path: Path = field(default_factory=_default_workspace)
    temperature: float = field(default=0.7)
    max_output_tokens: int | None = field(default=None)
    diagnostics: DiagnosticsConfig = field(default_factory=DiagnosticsConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    workspace_dir: Path = field(default_factory=Path.cwd)
    cache_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("PENGUIN_CACHE_DIR", "~/.cache/penguin")
        ).expanduser()
    )
    # Fast startup configuration
    fast_startup: bool = field(default=False)
    model_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    agent_personas: dict[str, AgentPersonaConfig] = field(default_factory=dict)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    mcp: dict[str, Any] = field(default_factory=dict)
    elastic: Any = field(default=None)
    context: ContextPolicy = field(default_factory=ContextPolicy)
    memory: dict[str, Any] = field(default_factory=memory_settings)
    tools: dict[str, Any] = field(default_factory=tool_settings)
    browser: BrowserConfig = field(default_factory=BrowserConfig)

    @property
    def model(self) -> dict[str, Any]:
        """Project public model settings without exposing API keys or callables."""
        from penguin.config_access import public_model_settings

        return public_model_settings(self.model_config)

    def __post_init__(self) -> None:
        if not isinstance(self.diagnostics, DiagnosticsConfig):
            self.diagnostics = DiagnosticsConfig.from_dict(self.diagnostics)
        self.context = ContextPolicy.from_config(self)
        self.browser = BrowserConfig.from_config(self)
        # Initialize model_config if it's None
        if self.model_config is None:
            # Import inside the method to avoid circular imports
            from penguin.llm.model_config import ModelConfig as LLMModelConfig

            self.model_config = LLMModelConfig.from_env()
        if self.model_configs is None:
            self.model_configs = {}
        if self.agent_personas is None:
            self.agent_personas = {}
        self.skills = SkillsConfig.from_config(self)
        if self.output is None:
            self.output = OutputConfig()
        if self.elastic is None:
            from penguin.core_runtime.elastic_governor import ElasticRuntimeConfig

            self.elastic = ElasticRuntimeConfig.from_dict_and_env()

    @classmethod
    def load_config(cls, config_path: Path | None = None) -> Config:
        """Resolve user and project configuration or load an explicit file."""
        from penguin.config import _load_typed_config

        return _load_typed_config(cls, config_path)

    def get(self, name: str, default: Any = None) -> Any:
        """Read the same public settings as a dictionary consumer."""
        return self.to_dict().get(name, default)

    def to_dict(self) -> dict[str, Any]:
        export = getattr(self.model_config, "get_config", None)
        model_config = export() if callable(export) and self.model_config.model else {}
        return {
            "default_model_config": model_config,
            "api": {"base_url": self.api.base_url},
            "model": self.model,
            "performance": {"fast_startup": self.fast_startup},
            "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
            "context": self.context.model_dump(mode="json"),
            "memory": memory_settings(self),
            "tools": tool_settings(self),
            "global_temperature": self.temperature,
            "global_max_output_tokens": self.max_output_tokens,
            "diagnostics": self.diagnostics.to_dict(),
            "security": self.security.to_dict(),
            "output": {
                "prompt_style": getattr(self.output, "prompt_style", "steps_final"),
                "show_tool_results": getattr(self.output, "show_tool_results", True),
            },
            "workspace_dir": str(self.workspace_dir),
            "skills": self.skills.model_dump(mode="json"),
            "mcp": deepcopy(self.mcp),
            "browser": self.browser.model_dump(mode="json", exclude_none=True),
            "cache_dir": str(self.cache_dir),
            "workspace_path": str(self.workspace_path),
            "model_configs": deepcopy(self.model_configs),
            "agent_personas": {
                name: persona.to_dict() for name, persona in self.agent_personas.items()
            },
            "elastic": self.elastic.to_dict()
            if hasattr(self.elastic, "to_dict")
            else {},
        }
