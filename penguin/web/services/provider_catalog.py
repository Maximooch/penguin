"""General-purpose provider catalog helpers.

These helpers are backend utilities and intentionally avoid OpenCode-specific
payload shapes. They derive provider/model data from Penguin runtime state.
"""

from __future__ import annotations

import logging
import os
import time
from threading import RLock
from typing import Any

import httpx

from penguin.llm.local_endpoint import LOCAL_PROVIDERS
from penguin.llm.responses_capabilities import responses_capabilities
from penguin.web.services.provider_credentials import get_provider_credentials
from penguin.web.services.reasoning_variants import (
    model_reasoning_levels,
    reasoning_effort_from_metadata,
    reasoning_efforts_from_metadata,
)

logger = logging.getLogger(__name__)

_PROVIDER_METADATA: dict[str, dict[str, Any]] = {
    "openai": {
        "name": "OpenAI",
        "env": ["OPENAI_API_KEY"],
        "api_url": "https://api.openai.com/v1",
        "api_npm": "@ai-sdk/openai",
    },
    "openrouter": {
        "name": "OpenRouter",
        "env": ["OPENROUTER_API_KEY"],
        "api_url": "https://openrouter.ai/api/v1",
        "api_npm": "@openrouter/ai-sdk-provider",
    },
    "anthropic": {
        "name": "Anthropic",
        "env": ["ANTHROPIC_API_KEY"],
        "api_url": "https://api.anthropic.com/v1",
        "api_npm": "@ai-sdk/anthropic",
    },
    "google": {
        "name": "Google",
        "env": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
        "api_url": "",
        "api_npm": "@ai-sdk/google",
    },
    "ollama": {
        "name": "Ollama",
        "env": ["OLLAMA_HOST"],
        "api_url": "http://localhost:11434/v1",
        "api_npm": "@ai-sdk/openai-compatible",
    },
    "local": {
        "name": "Local Chat Completions",
        "env": ["PENGUIN_LOCAL_ENDPOINT"],
        "api_url": "http://localhost:1234/v1",
        "api_npm": "@ai-sdk/openai-compatible",
    },
    "ollama_cloud": {
        "name": "Ollama Cloud",
        "env": [],
        "api_url": "https://ollama.com/v1",
        "api_npm": "@ai-sdk/openai-compatible",
    },
    "modal": {
        "name": "Modal",
        "env": [
            "MODAL_AUTH_MODE",
            "MODAL_ENDPOINT",
            "MODAL_MODEL",
            "MODAL_PROXY_TOKEN_ID",
            "MODAL_PROXY_TOKEN_SECRET",
        ],
        "api_url": "https://<your-endpoint>.modal.direct/v1",
        "api_npm": "@ai-sdk/openai-compatible",
    },
    "runinfra": {
        "name": "RunInfra",
        "env": ["RUNINFRA_GATEWAY_KEY"],
        "api_url": "https://api.runinfra.ai/v1",
        "api_npm": "@ai-sdk/openai-compatible",
    },
}

_MODELS_DEV_API_URL = "https://models.dev/api.json"
_MODELS_DEV_CACHE_TTL_SECONDS = 600.0
_MODELS_DEV_CACHE_LOCK = RLock()
_MODELS_DEV_CACHE: dict[str, Any] = {
    "fetched_at": 0.0,
    "providers": {},
}
_OPENAI_CODEX_MODELS_URL = "https://chatgpt.com/backend-api/codex/models"
_OPENAI_CODEX_MODELS_CLIENT_VERSION = "1.0.0"
_OPENAI_CODEX_MODELS_CACHE_TTL_SECONDS = 600.0
_OPENAI_CODEX_MODELS_CACHE_LOCK = RLock()
_OPENAI_CODEX_MODELS_CACHE: dict[str, Any] = {
    "fetched_at": 0.0,
    "cache_key": "",
    "models": {},
}


def _codex_service_tier_ids(item: dict[str, Any]) -> list[str]:
    """Collect the speed tiers a Codex catalog entry advertises.

    Newer catalogs list ``service_tiers`` as ``[{"id": ...}]``; older ones use
    ``additional_speed_tiers`` strings, and some only set a default tier.
    """
    tiers: list[str] = []
    raw: list[Any] = []
    for name in ("service_tiers", "additional_speed_tiers"):
        entries = item.get(name)
        if isinstance(entries, list):
            raw.extend(entries)
    raw.append(item.get("default_service_tier"))
    for entry in raw:
        tier = entry.get("id") if isinstance(entry, dict) else entry
        if isinstance(tier, str) and tier.strip():
            normalized = tier.strip().lower()
            if normalized not in tiers:
                tiers.append(normalized)
    return tiers


def _coerce_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except Exception:
        return default
    return parsed if parsed > 0 else default


def _coerce_non_negative_float(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except Exception:
        return default
    if parsed < 0:
        return default
    return parsed


def _models_dev_cost_payload(raw_cost: Any) -> dict[str, Any]:
    if not isinstance(raw_cost, dict):
        return {
            "input": 0.0,
            "output": 0.0,
            "cache": {"read": 0.0, "write": 0.0},
        }
    return {
        "input": _coerce_non_negative_float(
            raw_cost.get("input", raw_cost.get("prompt")),
            0.0,
        ),
        "output": _coerce_non_negative_float(
            raw_cost.get("output", raw_cost.get("completion")),
            0.0,
        ),
        "cache": {
            "read": _coerce_non_negative_float(
                raw_cost.get("cache_read", raw_cost.get("input_cache_read")),
                0.0,
            ),
            "write": _coerce_non_negative_float(
                raw_cost.get("cache_write", raw_cost.get("input_cache_write")),
                0.0,
            ),
        },
    }


def models_dev_catalog() -> dict[str, dict[str, Any]]:
    """Return cached models.dev provider catalog keyed by provider id."""
    now = time.time()
    with _MODELS_DEV_CACHE_LOCK:
        fetched_at = float(_MODELS_DEV_CACHE.get("fetched_at") or 0.0)
        cached = _MODELS_DEV_CACHE.get("providers")
        if (
            isinstance(cached, dict)
            and cached
            and now - fetched_at <= _MODELS_DEV_CACHE_TTL_SECONDS
        ):
            return {
                str(key): value
                for key, value in cached.items()
                if isinstance(key, str) and isinstance(value, dict)
            }

    fetched: dict[str, dict[str, Any]] = {}
    headers = {
        "User-Agent": "penguin-web/1.0 (+https://github.com/maximusputnam/penguin)",
        "Accept": "application/json",
    }
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.get(_MODELS_DEV_API_URL, headers=headers)
            response.raise_for_status()
            payload = response.json()
        if isinstance(payload, dict):
            for provider_id, provider_payload in payload.items():
                if not isinstance(provider_id, str) or not isinstance(
                    provider_payload, dict
                ):
                    continue
                fetched[provider_id.strip().lower()] = provider_payload
    except Exception:
        return {}

    with _MODELS_DEV_CACHE_LOCK:
        _MODELS_DEV_CACHE["fetched_at"] = time.time()
        _MODELS_DEV_CACHE["providers"] = fetched

    return fetched


def _models_dev_provider_models_from_catalog(
    catalog: dict[str, dict[str, Any]],
    target_provider_ids: set[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    targets = {
        provider_id.strip().lower()
        for provider_id in target_provider_ids
        if isinstance(provider_id, str) and provider_id.strip()
    }
    if not targets:
        return {}

    if not catalog:
        return {}

    discovered: dict[str, dict[str, dict[str, Any]]] = {}
    for provider_id in sorted(targets):
        provider_payload = catalog.get(provider_id)
        if not isinstance(provider_payload, dict):
            continue

        models_payload = provider_payload.get("models")
        if not isinstance(models_payload, dict):
            continue

        provider_models: dict[str, dict[str, Any]] = {}
        for model_key, raw_model in models_payload.items():
            if isinstance(raw_model, dict):
                model_payload = raw_model
            else:
                continue

            raw_id = model_payload.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                if isinstance(model_key, str) and model_key.strip():
                    raw_id = model_key.strip()
                else:
                    continue

            model_id = canonical_model_id(provider_id, raw_id)
            if not model_id:
                continue

            raw_limit = model_payload.get("limit")
            limit_payload = raw_limit if isinstance(raw_limit, dict) else {}
            context_window = _coerce_positive_int(limit_payload.get("context"), 131072)
            max_output_tokens = _coerce_positive_int(
                limit_payload.get("output"), max(context_window // 4, 1)
            )

            release_date = model_payload.get("release_date")
            conf: dict[str, Any] = {
                "provider": provider_id,
                "model": model_id,
                "name": model_payload.get("name") or model_id,
                "context_window": context_window,
                "max_output_tokens": max_output_tokens,
                "vision_enabled": bool(model_payload.get("attachment", False)),
                "reasoning_enabled": bool(model_payload.get("reasoning", False)),
                "cost": _models_dev_cost_payload(model_payload.get("cost")),
            }
            if isinstance(release_date, str) and release_date.strip():
                conf["release_date"] = release_date.strip()

            provider_models[model_id] = conf

        if provider_models:
            discovered[provider_id] = provider_models

    return discovered


def models_dev_cached_provider_models(
    target_provider_ids: set[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return provider-local model configs from the cached models.dev catalog."""
    with _MODELS_DEV_CACHE_LOCK:
        cached = _MODELS_DEV_CACHE.get("providers")
        catalog = (
            {
                str(key): value
                for key, value in cached.items()
                if isinstance(key, str) and isinstance(value, dict)
            }
            if isinstance(cached, dict)
            else {}
        )

    return _models_dev_provider_models_from_catalog(catalog, target_provider_ids)


def models_dev_provider_models(
    target_provider_ids: set[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return provider-local model configs derived from models.dev data."""
    return _models_dev_provider_models_from_catalog(
        models_dev_catalog(),
        target_provider_ids,
    )


def _openai_codex_model_input_modalities(raw_value: Any) -> list[str]:
    if not isinstance(raw_value, list):
        return []
    return [
        str(item).strip().lower()
        for item in raw_value
        if isinstance(item, str) and item.strip()
    ]


# TODO: Look into this later, could be an issue.
def _openai_codex_cache_key(credential_record: dict[str, Any] | None) -> str | None:
    if not isinstance(credential_record, dict):
        return None
    if credential_record.get("type") != "oauth":
        return None

    access = credential_record.get("access")
    if not isinstance(access, str) or not access.strip():
        return None

    account_id = credential_record.get("accountId")
    account_key = account_id.strip() if isinstance(account_id, str) else ""
    if account_key:
        return f"account:{account_key}"
    return f"token:{access[-12:]}"


def codex_oauth_cached_provider_models(
    credential_record: dict[str, Any] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return cached ChatGPT-backed Codex OAuth models when available."""
    cache_key = _openai_codex_cache_key(credential_record)
    if not cache_key:
        return {}

    with _OPENAI_CODEX_MODELS_CACHE_LOCK:
        cached_models = _OPENAI_CODEX_MODELS_CACHE.get("models")
        cached_key = str(_OPENAI_CODEX_MODELS_CACHE.get("cache_key") or "")
        if cache_key != cached_key or not isinstance(cached_models, dict):
            return {}
        models = {
            str(key): value
            for key, value in cached_models.items()
            if isinstance(key, str) and isinstance(value, dict)
        }

    return {"openai": models} if models else {}


def apply_cached_codex_model_metadata(model_config: Any) -> None:
    """Hydrate an OpenAI model config from cached Codex OAuth metadata."""

    if model_config is None:
        return
    provider_id = str(getattr(model_config, "provider", "") or "").strip().lower()
    if provider_id != "openai":
        return
    model_id = str(getattr(model_config, "model", "") or "").strip()
    if model_id.startswith("openai/"):
        model_id = model_id.split("/", 1)[1]
    auth_record = get_provider_credentials().get("openai")
    metadata = (
        codex_oauth_cached_provider_models(auth_record).get("openai", {}).get(model_id)
    )
    if not isinstance(metadata, dict):
        return

    # These are independent of reasoning levels. Some models advertise only
    # text or tool capabilities, or explicitly decline summary parameters.
    for key, value in responses_capabilities(metadata).items():
        setattr(model_config, key, value)

    raw_levels = metadata.get("supported_reasoning_levels")
    if not isinstance(raw_levels, (list, tuple)):
        return
    levels = model_reasoning_levels(provider_id, model_id, raw_levels)
    model_config.supported_reasoning_levels = list(levels)
    model_config.supports_reasoning = bool(levels)
    if not levels:
        return
    reasoning_enabled_explicit = _model_config_field_was_explicit(
        model_config,
        "reasoning_enabled",
        "_reasoning_enabled_explicit",
    )
    if reasoning_enabled_explicit and not bool(
        getattr(model_config, "reasoning_enabled", False)
    ):
        return

    current_effort = reasoning_effort_from_metadata(
        getattr(model_config, "reasoning_effort", None)
    )
    if (
        _model_config_field_was_explicit(
            model_config,
            "reasoning_effort",
            "_reasoning_effort_explicit",
        )
        and current_effort in levels
    ):
        return
    default_effort = reasoning_effort_from_metadata(
        metadata.get("default_reasoning_level")
    )
    if not bool(getattr(model_config, "reasoning_enabled", False)):
        return
    if default_effort in levels:
        model_config.reasoning_effort = default_effort
        return

    fixed_levels = [level for level in levels if level != "persistent"]
    if not fixed_levels:
        return
    fallback_effort = fixed_levels[(len(fixed_levels) - 1) // 2]
    if current_effort not in levels:
        logger.warning(
            "Replacing unsupported reasoning effort %r for model %s with %r; "
            "supported=%s",
            current_effort,
            model_id,
            fallback_effort,
            list(levels),
        )
        model_config.reasoning_effort = fallback_effort


def _model_config_field_was_explicit(
    model_config: Any,
    field_name: str,
    marker_name: str,
) -> bool:
    """Return whether a reasoning field was explicitly configured."""

    marker = getattr(model_config, marker_name, None)
    if marker is not None:
        return bool(marker)
    try:
        values = vars(model_config)
    except TypeError:
        values = {}
    return field_name in values


def codex_oauth_provider_models(
    credential_record: dict[str, Any] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Return OpenAI models available to a ChatGPT-backed Codex OAuth account."""
    cache_key = _openai_codex_cache_key(credential_record)
    if not cache_key:
        return {}

    access = str(credential_record.get("access") or "").strip()
    account_id = credential_record.get("accountId")
    account_key = account_id.strip() if isinstance(account_id, str) else ""
    now = time.time()
    with _OPENAI_CODEX_MODELS_CACHE_LOCK:
        fetched_at = float(_OPENAI_CODEX_MODELS_CACHE.get("fetched_at") or 0.0)
        cached_models = _OPENAI_CODEX_MODELS_CACHE.get("models")
        cached_key = str(_OPENAI_CODEX_MODELS_CACHE.get("cache_key") or "")
        if (
            cache_key == cached_key
            and isinstance(cached_models, dict)
            and cached_models
            and now - fetched_at <= _OPENAI_CODEX_MODELS_CACHE_TTL_SECONDS
        ):
            return {
                "openai": {
                    str(key): value
                    for key, value in cached_models.items()
                    if isinstance(key, str) and isinstance(value, dict)
                }
            }

    headers = {
        "Authorization": f"Bearer {access.strip()}",
        "Accept": "application/json",
        "User-Agent": "penguin-web/1.0",
    }
    if account_key:
        headers["ChatGPT-Account-ID"] = account_key

    discovered: dict[str, dict[str, Any]] = {}
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.get(
                _OPENAI_CODEX_MODELS_URL,
                headers=headers,
                params={"client_version": _OPENAI_CODEX_MODELS_CLIENT_VERSION},
            )
            response.raise_for_status()
            payload = response.json()
    except Exception:
        return {}

    models_payload = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models_payload, list):
        return {}

    for item in models_payload:
        if not isinstance(item, dict):
            continue
        raw_slug = item.get("slug")
        if not isinstance(raw_slug, str) or not raw_slug.strip():
            continue
        if str(item.get("visibility") or "").strip().lower() != "list":
            continue

        model_id = canonical_model_id("openai", raw_slug)
        context_window = _coerce_positive_int(
            item.get("context_window") or item.get("max_context_window"),
            131072,
        )
        max_context_window = _coerce_positive_int(
            item.get("max_context_window"),
            context_window,
        )
        input_modalities = _openai_codex_model_input_modalities(
            item.get("input_modalities")
        )
        supported_reasoning_levels = reasoning_efforts_from_metadata(
            item.get("supported_reasoning_levels")
        )
        reasoning_enabled = bool(supported_reasoning_levels)
        default_reasoning_level = reasoning_effort_from_metadata(
            item.get("default_reasoning_level")
        )
        priority = item.get("priority")

        conf: dict[str, Any] = {
            "provider": "openai",
            "model": model_id,
            "name": item.get("display_name") or model_id,
            "context_window": context_window,
            "max_context_window_tokens": max_context_window,
            "max_output_tokens": 128000,
            "vision_enabled": "image" in input_modalities,
            "reasoning_enabled": reasoning_enabled,
            "source": "codex",
        }
        if supported_reasoning_levels:
            conf["supported_reasoning_levels"] = list(supported_reasoning_levels)
        if default_reasoning_level:
            conf["default_reasoning_level"] = default_reasoning_level
        conf.update(responses_capabilities(item))
        if isinstance(priority, int):
            conf["priority"] = priority
        service_tiers = _codex_service_tier_ids(item)
        if service_tiers:
            conf["service_tiers"] = service_tiers
        discovered[model_id] = conf

    if not discovered:
        return {}

    with _OPENAI_CODEX_MODELS_CACHE_LOCK:
        _OPENAI_CODEX_MODELS_CACHE["fetched_at"] = time.time()
        _OPENAI_CODEX_MODELS_CACHE["cache_key"] = cache_key
        _OPENAI_CODEX_MODELS_CACHE["models"] = discovered

    return {"openai": discovered}


def canonical_model_id(provider_id: str, model_id: str) -> str:
    """Return provider-local model id.

    Provider-local IDs should not repeat the provider prefix for providers that
    already namespace model IDs at the provider layer (for example
    ``openai/gpt-5`` under provider ``openai`` becomes ``gpt-5``).
    """
    model_value = str(model_id or "").strip()
    provider_value = str(provider_id or "").strip().lower()
    if not model_value:
        return model_value
    if not provider_value or provider_value in LOCAL_PROVIDERS:
        return model_value

    if "/" not in model_value:
        return model_value

    prefix, remainder = model_value.split("/", 1)
    if prefix.strip().lower() == provider_value and remainder.strip():
        return remainder.strip()
    return model_value


def qualified_model_ref(provider_id: str, model_id: str) -> str:
    """Return ``provider/model`` selector used by config payloads."""
    provider_value = str(provider_id or "").strip().lower()
    canonical = canonical_model_id(provider_value, model_id)
    if not canonical:
        return canonical
    if provider_value:
        return f"{provider_value}/{canonical}"
    return canonical


def model_provider(model_id: str, conf: dict[str, Any]) -> str:
    """Resolve model provider from config and model id."""
    provider = conf.get("provider")
    if isinstance(provider, str) and provider.strip():
        return provider.strip().lower()
    if "/" in model_id:
        return model_id.split("/", 1)[0].strip().lower()
    return "unknown"


def model_limit(conf: dict[str, Any]) -> tuple[int, int]:
    """Resolve context and output token limits with safe defaults."""
    if conf.get("source") == "local":
        # The compatibility schema expects numbers. Zero denotes an unknown
        # server limit, independent of Penguin's own configured request budget.
        return (conf.get("context_window") or 0, 0)
    context = (
        conf.get("context_window") or conf.get("max_context_window_tokens") or 131072
    )
    output = conf.get("max_output_tokens") or conf.get("max_tokens") or 8192
    try:
        context_int = int(context)
    except Exception:
        context_int = 131072
    try:
        output_int = int(output)
    except Exception:
        output_int = 8192
    return max(context_int, 1), max(output_int, 1)


def provider_name(provider_id: str) -> str:
    """Return display name for a provider id."""
    metadata = _PROVIDER_METADATA.get(provider_id.strip().lower())
    if metadata and isinstance(metadata.get("name"), str):
        return str(metadata["name"])
    return provider_id.title()


def provider_env(provider_id: str) -> list[str]:
    """Return env vars commonly used by the provider."""
    metadata = _PROVIDER_METADATA.get(provider_id.strip().lower())
    env = metadata.get("env") if isinstance(metadata, dict) else None
    if isinstance(env, list):
        return [str(item) for item in env if isinstance(item, str)]
    if provider_id.strip():
        return [f"{provider_id.strip().upper()}_API_KEY"]
    return []


def provider_api(provider_id: str) -> tuple[str, str]:
    """Return provider API URL and npm package hint."""
    metadata = _PROVIDER_METADATA.get(provider_id.strip().lower())
    if not isinstance(metadata, dict):
        return "", "@ai-sdk/openai-compatible"
    raw_api_url = metadata.get("api_url")
    api_url = raw_api_url if isinstance(raw_api_url, str) else ""
    raw_api_npm = metadata.get("api_npm")
    api_npm = (
        raw_api_npm if isinstance(raw_api_npm, str) else "@ai-sdk/openai-compatible"
    )
    return api_url, api_npm


def current_model_string(core: Any) -> str | None:
    """Return current model as provider-qualified string when possible."""
    current_model = (
        core.get_current_model() if hasattr(core, "get_current_model") else None
    )
    if not isinstance(current_model, dict):
        return None

    model_id = current_model.get("model")
    provider_id = current_model.get("provider")
    if not isinstance(model_id, str) or not model_id:
        return None

    return qualified_model_ref(str(provider_id or ""), model_id)


def collect_provider_models(core: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """Collect provider->model map from Penguin config and runtime model."""
    providers: dict[str, dict[str, dict[str, Any]]] = {}

    model_configs = getattr(getattr(core, "config", None), "model_configs", {}) or {}
    if isinstance(model_configs, dict):
        for model_id, raw_conf in model_configs.items():
            if not isinstance(model_id, str):
                continue
            conf = raw_conf if isinstance(raw_conf, dict) else {}
            provider_id = model_provider(model_id, conf)
            canonical = canonical_model_id(provider_id, model_id)
            providers.setdefault(provider_id, {})[canonical] = conf

    available_models = (
        core.list_available_models() if hasattr(core, "list_available_models") else []
    )
    if isinstance(available_models, list):
        for item in available_models:
            if not isinstance(item, dict):
                continue
            raw_model_id = item.get("id") or item.get("model")
            if not isinstance(raw_model_id, str) or not raw_model_id.strip():
                continue
            provider_id = model_provider(raw_model_id, item)
            canonical = canonical_model_id(provider_id, raw_model_id)
            providers.setdefault(provider_id, {}).setdefault(canonical, dict(item))

    current_model = (
        core.get_current_model() if hasattr(core, "get_current_model") else None
    )
    if isinstance(current_model, dict):
        model_id = current_model.get("model")
        provider_id = current_model.get("provider")
        if isinstance(model_id, str) and model_id:
            pid = (
                provider_id.strip().lower()
                if isinstance(provider_id, str) and provider_id.strip()
                else model_provider(model_id, current_model)
            )
            canonical = canonical_model_id(pid, model_id)
            providers.setdefault(pid, {}).setdefault(canonical, current_model)

    return providers


def provider_ids(core: Any) -> set[str]:
    """Return provider ids available for connection or relevant to runtime."""
    # Provider discovery must not depend on already having credentials or a
    # configured model; otherwise a workspace-only first run has no providers
    # to connect to. Metadata is the stable baseline, while config/runtime/env
    # sources add custom providers and active aliases.
    ids = set(_PROVIDER_METADATA.keys())
    ids.update(collect_provider_models(core).keys())
    current_model = (
        core.get_current_model() if hasattr(core, "get_current_model") else None
    )
    if isinstance(current_model, dict):
        provider_id = current_model.get("provider")
        if isinstance(provider_id, str) and provider_id.strip():
            ids.add(provider_id.strip().lower())
    ids.update(env_connected_provider_ids())
    return ids


def env_connected_provider_ids() -> set[str]:
    """Return providers with connection hints present in environment."""
    ids: set[str] = set()
    for provider_id in _PROVIDER_METADATA:
        if provider_id in LOCAL_PROVIDERS:
            continue
        candidates = provider_env(provider_id)
        if any(os.getenv(name) for name in candidates):
            ids.add(provider_id)
    return ids
