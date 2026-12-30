"""Plugin settings with the same configuration objects as the main package."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from .plugin_config import (
    PluginConfigManager,
    PluginSettings,
    PluginSystemConfig,
    create_default_plugin_config,
    get_plugin_config,
    get_plugin_config_manager,
)

__all__ = [
    "PluginConfigManager",
    "PluginSettings",
    "PluginSystemConfig",
    "create_default_plugin_config",
    "get_plugin_config",
    "get_plugin_config_manager",
]


def __getattr__(name: str) -> Any:
    """Resolve legacy explicit imports against the canonical configuration."""
    if not name.startswith("_"):
        config = import_module("penguin.config")
        if name in config.__all__:
            return getattr(config, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
