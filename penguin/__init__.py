"""Penguin's Python entry points.

Importing Penguin loads only the version metadata. Use the blocking agent
inside a context manager, or create an asynchronous client in an event loop.

    from penguin import PenguinAgent

    with PenguinAgent() as agent:
        reply = agent.chat("Describe the project.")

See docs/docs/usage/python_api_reference.md for configuration and ownership.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from ._version import __author__, __email__, __license__, __version__

# Use Python's module cache. A dependency failure should identify the actual
# missing dependency, even when importing through a convenience name.
_EXPORTS = {
    "PenguinCore": ".core",
    "PenguinAgent": ".agent",
    "PenguinAgentAsync": ".agent",
    "Engine": ".engine",
    "EngineSettings": ".engine",
    "ProjectManager": ".project",
    "Project": ".project",
    "Task": ".project",
    "CheckpointManager": ".system.checkpoint_manager",
    "CheckpointConfig": ".system.checkpoint_manager",
    "CheckpointType": ".system.checkpoint_manager",
    "CheckpointMetadata": ".system.checkpoint_manager",
    "ModelConfig": ".llm.model_config",
    "ConversationManager": ".system.conversation_manager",
    "Session": ".system.state",
    "Message": ".system.state",
    "MessageCategory": ".system.state",
    "PenguinClient": ".api_client",
    "ChatOptions": ".api_client",
    "TaskOptions": ".api_client",
    "CheckpointInfo": ".api_client",
    "ModelInfo": ".api_client",
    "create_client": ".api_client",
}
_OPTIONAL = {
    "PenguinCLI": ".cli",
    "get_cli_app": ".cli",
    "create_app": ".web",
    "PenguinAPI": ".web",
    "PenguinWeb": ".web",
}
_MODULES = {
    "agent",
    "api",
    "api_client",
    "cli",
    "config",
    "core",
    "core_runtime",
    "engine",
    "local_task",
    "llm",
    "memory",
    "multi",
    "orchestration",
    "project",
    "run_mode",
    "security",
    "system",
    "tools",
    "utils",
    "web",
}

__all__ = [
    *_EXPORTS,
    "config",
    "__author__",
    "__email__",
    "__license__",
    "__version__",
]


def __getattr__(name: str) -> Any:
    """Resolve each public name through its installed module, in any order."""
    if name in _MODULES:
        return import_module(f".{name}", __name__)
    target = _EXPORTS.get(name) or _OPTIONAL.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(target, __name__), name)


def __dir__() -> list[str]:
    """List available imports without importing the runtime."""
    return sorted(set(globals()) | set(__all__) | _OPTIONAL.keys() | _MODULES)
