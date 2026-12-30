"""Build a complete CLI runtime before publishing any compatibility globals."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from copy import copy, deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.cli.model_runtime import resolve_cli_model
from penguin.config_access import public_model_settings, setting

if TYPE_CHECKING:
    from penguin.llm.model_config import ModelConfig

__all__ = ["CliRuntime", "build_runtime", "compatible_config"]

logger = logging.getLogger(__name__)


class _Settings(dict[str, Any]):
    """Expose mapping keys as attributes for legacy core consumers."""

    def __getattr__(self, name: str) -> Any:
        if name not in self:
            raise AttributeError(name)
        value = self[name]
        return _Settings(value) if isinstance(value, Mapping) else value


def compatible_config(config: Any) -> Any:
    """Adapt only the outer mapping, leaving nested user dictionaries intact."""
    if not isinstance(config, Mapping):
        return config
    wrapped = _Settings(config)
    wrapped.setdefault("diagnostics", {"enabled": False})
    return wrapped


@dataclass(frozen=True, repr=False)
class CliRuntime:
    """All initialized services for a single CLI invocation."""

    config: Any
    model: ModelConfig
    client: Any
    tools: Any
    core: Any
    interface: Any


def _select_config(config: Any, model: ModelConfig) -> tuple[Any, dict[str, Any]]:
    """Keep core and tools on the same model without modifying loaded settings."""
    if isinstance(config, Mapping):
        runtime = compatible_config(deepcopy(dict(config)))
        runtime.update(
            model_config=model,
            model=public_model_settings(model),
            temperature=model.temperature,
            max_output_tokens=model.max_output_tokens,
            default_model_config=model.get_config(),
        )
        runtime["api"] = {**(runtime.get("api") or {}), "base_url": model.api_base}
        raw = dict(runtime)
        raw.pop("model_config", None)
        return runtime, raw

    runtime = copy(config)
    runtime.model_config = model
    runtime.temperature = model.temperature
    runtime.max_output_tokens = model.max_output_tokens
    api = setting(config, "api")
    if isinstance(api, Mapping):
        runtime.api = {**api, "base_url": model.api_base}
    elif api is not None:
        runtime.api = copy(api)
        runtime.api.base_url = model.api_base
    export = getattr(runtime, "to_dict", None)
    if callable(export):
        return runtime, export()
    # Legacy object providers sometimes expose a model() method or store the
    # whole client configuration in __dict__. Pass only public model fields.
    raw = {
        name: deepcopy(value)
        for name, value in vars(runtime).items()
        if not name.startswith("_")
        and name not in {"model_config", "model", "api"}
        and not callable(value)
    }
    raw.update(
        model=public_model_settings(model),
        api={"base_url": model.api_base},
        default_model_config=model.get_config(),
    )
    return runtime, raw


async def _close(owner: Any, *methods: str) -> None:
    """Release one partially initialized resource and preserve the startup error."""
    for name in methods:
        close = getattr(owner, name, None)
        if callable(close):
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning(
                    "CLI startup cleanup failed for %s (%s)", name, type(exc).__name__
                )
            return


async def build_runtime(
    *,
    load_config: Callable[[], Any],
    ensure_env: Callable[[], None],
    default_model: str,
    default_provider: str,
    model_override: str | None,
    no_streaming: bool,
    fast_startup: bool,
    client_factory: Callable[..., Any],
    tool_factory: Callable[..., Any],
    core_factory: Callable[..., Any],
    interface_factory: Callable[..., Any],
    register_core: Callable[[Any], None],
    system_prompt: str,
    log_error: Callable[..., Any],
) -> CliRuntime:
    """Construct services in dependency order, cleaning up if a factory fails."""
    loaded = load_config()
    ensure_env()
    model = resolve_cli_model(
        loaded,
        model_override=model_override,
        default_model=default_model,
        default_provider=default_provider,
        no_streaming=no_streaming,
    )
    config, tool_settings = _select_config(loaded, model)
    use_fast_startup = fast_startup or bool(
        setting(
            config,
            "fast_startup",
            setting(setting(config, "performance"), "fast_startup", False),
        )
    )
    async with AsyncExitStack() as rollback:
        client = client_factory(model_config=model)
        rollback.push_async_callback(_close, client, "aclose", "close")
        client.set_system_prompt(system_prompt)
        tools = tool_factory(tool_settings, log_error, fast_startup=use_fast_startup)
        rollback.push_async_callback(
            _close, tools, "close_memory_provider", "stop_memory_indexing"
        )
        rollback.push_async_callback(_close, tools, "close_mcp")
        rollback.push_async_callback(_close, tools, "shutdown_background_agents")
        core = core_factory(
            config=config, api_client=client, tool_manager=tools, model_config=model
        )
        rollback.push_async_callback(
            _close, getattr(core, "conversation_manager", None), "close"
        )
        rollback.push_async_callback(
            _close, getattr(tools, "_process_tools", None), "cleanup"
        )
        interface = interface_factory(core)
        rollback.push_async_callback(_close, interface, "aclose", "close")
        register_core(core)
        rollback.pop_all()
        return CliRuntime(config, model, client, tools, core, interface)
