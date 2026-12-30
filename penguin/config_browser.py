"""Trusted local browser settings. No backend imports at configuration time."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

__all__ = ["BrowserConfig", "BrowserHarnessConfig"]


class _BrowserSettings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )


class BrowserHarnessConfig(_BrowserSettings):
    """Local browser-harness daemon identity, discovery and artifact settings."""

    enabled: bool = True
    use_real_chrome: bool = True
    remote_enabled: bool = False
    name: str | None = None
    bu_name: str | None = None
    started_by_penguin: bool = True
    skills_dir: str | None = None
    agent_workspace: str | None = None
    domain_skills: bool = False
    domain_skill_roots: tuple[str, ...] = ()
    screenshot_dir: str | None = None
    screenshot_max_dim: int = Field(1800, ge=1)
    tmp_dir: str | None = None
    ownership_path: str | None = None
    cdp_url: str | None = Field(None, repr=False)
    cdp_ws: str | None = Field(None, repr=False)

    @field_validator("domain_skill_roots", mode="before")
    @classmethod
    def _normalize_roots(cls, value: Any) -> Any:
        if isinstance(value, str):
            return (value,)
        return tuple(value) if isinstance(value, list) else value

    @field_validator("remote_enabled")
    @classmethod
    def _local_only(cls, value: bool) -> bool:
        if value:
            raise ValueError("Remote browser sessions are not supported")
        return value

    @field_validator("cdp_url", "cdp_ws")
    @classmethod
    def _validate_endpoint(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        error = "Use a loopback debugging URL with a port and no credentials"
        try:
            target = urlsplit(value)
            port = target.port
        except ValueError:
            raise ValueError(error) from None
        schemes = {"http", "https"} if info.field_name == "cdp_url" else {"ws", "wss"}
        if (
            target.scheme not in schemes
            or target.hostname not in {"127.0.0.1", "::1", "localhost"}
            or not port
            or target.username is not None
            or target.password is not None
            or target.query
            or target.fragment
            or "\\" in value
            or any(ord(c) < 33 for c in value)
        ):
            raise ValueError(error)
        return value


class BrowserConfig(_BrowserSettings):
    """Choose an optional backend without implicitly opting into remote services."""

    backend: Literal["auto", "harness", "pydoll", "disabled"] = "auto"
    harness: BrowserHarnessConfig = Field(default_factory=BrowserHarnessConfig)

    @field_validator("backend", mode="before")
    @classmethod
    def _normalize_backend(cls, value: Any) -> Any:
        return "harness" if value == "browser-harness" else value

    @classmethod
    def from_config(cls, config: Any) -> BrowserConfig:
        """Resolve a browser section from either a typed or a mapping config."""
        if isinstance(config, cls):
            return config
        source = (
            config.get("browser", {})
            if isinstance(config, Mapping)
            else getattr(config, "browser", {})
        )
        if source is None or source is False:
            return cls(backend="disabled")
        return cls.model_validate(source)

    @property
    def harness_enabled(self) -> bool:
        """Report whether the user permits an attach to their real Chrome."""
        return (
            self.backend in {"auto", "harness"}
            and self.harness.enabled
            and self.harness.use_real_chrome
        )

    def allows_tool(self, name: str) -> bool:
        """Selecting a backend restricts both schemas and direct dispatch."""
        if name == "browser_status":
            return True
        if name.startswith("browser_"):
            return self.harness_enabled
        if name.startswith("pydoll_"):
            return self.backend in {"auto", "pydoll"}
        return True
