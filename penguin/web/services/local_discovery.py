"""Bounded, explicit local model discovery. Aggregate provider reads use cache only."""

from __future__ import annotations

import asyncio
import json
import re
import time
from copy import deepcopy
from dataclasses import dataclass, field, replace
from threading import RLock
from typing import Any

import httpx

from penguin.llm.local_endpoint import (
    LOCAL_PROVIDERS,
    LocalEndpoint,
    LocalEndpointError,
    local_endpoint,
    select_local_model,
    validate_local_model,
)

__all__ = [
    "LocalDiscovery",
    "cached_discovery",
    "discover_local",
    "local_model_candidates",
    "remember_local_selection",
]

_MAX_BYTES = 2 * 1024 * 1024
_MAX_MODELS = 2048
_PROBE_DEADLINE = 3.0
_TTL = 30.0
_FAILURE_TTL = 3.0
_LOCK = RLock()
_CACHE: dict[str, tuple[tuple[str, str, str], float, LocalDiscovery]] = {}
_GENERATION: dict[str, int] = {}
_HINTS = {
    "invalid_endpoint": "Check your local endpoint settings.",
    "unconfirmed": "Confirm this remote target in Penguin local setup first.",
    "unprobed": "Refresh to discover models on this server.",
    "unreachable": "Start the server or check its address from the Penguin backend.",
    "timeout": "The server did not answer in time. Check its address and refresh.",
    "incompatible": "Check the server protocol and endpoint root.",
    "unauthorized": "Check the credential for this endpoint.",
    "empty": "The server is available. Install or load a local model and refresh.",
    "ready": "Choose a model from this server.",
}


@dataclass(frozen=True)
class LocalDiscovery:
    """A credential-free observation, detached from a particular chat or session."""

    endpoint: LocalEndpoint | None
    state: str
    detected: bool = False
    authorized: bool = False
    version: str | None = None
    models: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def connected(self) -> bool:
        return self.detected and self.authorized

    @property
    def ready(self) -> bool:
        return self.connected and bool(self.models)

    def payload(self, current_model: str = "") -> dict[str, Any]:
        """Summarize provider state without treating a configured URL as reachable."""
        target = self.endpoint
        candidate = current_model or (target.selected_model if target else None)
        selected = candidate if self.ready and candidate in self.models else None
        return {
            "state": self.state,
            "message": _HINTS[self.state],
            "configured": bool(target and target.source in {"config", "env"}),
            "endpoint": target.url if target else None,
            "mode": target.mode if target else None,
            "warnings": target.warnings if target else [],
            "detected": self.detected,
            "authorized": self.authorized,
            "connected": self.connected,
            "ready": self.ready,
            "selected": bool(selected),
            "selected_model": selected,
            "model_count": len(self.models),
            "version": self.version,
        }


def _public(target: LocalEndpoint) -> LocalEndpoint:
    return replace(target, _token="")


def _cached(target: LocalEndpoint) -> LocalDiscovery:
    with _LOCK:
        cached = _CACHE.get(target.provider)
    if not target.trusted:
        return LocalDiscovery(_public(target), "unconfirmed")
    if cached and cached[0] == target.identity and cached[1] > time.monotonic():
        return replace(
            cached[2], endpoint=_public(target), models=deepcopy(cached[2].models)
        )
    return LocalDiscovery(_public(target), "unprobed")


def cached_discovery(
    provider: str, *, credentials: dict[str, dict[str, Any]] | None = None
) -> LocalDiscovery:
    """Read a current snapshot without network I/O."""
    try:
        target = local_endpoint(provider, credentials=credentials)
    except LocalEndpointError:
        return LocalDiscovery(None, "invalid_endpoint")
    return _cached(target)


def _models(provider: str, body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    compatible = provider == "local"
    entries = body.get("data" if compatible else "models")
    if not isinstance(entries, list) or len(entries) > _MAX_MODELS:
        raise ValueError
    models = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError
        name = (
            entry.get("id") if compatible else (entry.get("name") or entry.get("model"))
        )
        if provider == "ollama" and (
            entry.get("remote_host")
            or entry.get("remote_model")
            or (isinstance(name, str) and name.lower().endswith((":cloud", "-cloud")))
        ):
            continue
        name = validate_local_model(provider, name)
        metadata: dict[str, Any] = {}
        size = entry.get("size")
        if type(size) is int and size >= 0:
            metadata["size"] = size
        details = entry.get("details")
        if not isinstance(details, dict):
            details = {}
        for key in ("modified_at", "family", "parameter_size", "quantization_level"):
            value = entry.get(key) if key == "modified_at" else details.get(key)
            if isinstance(value, str) and value.isprintable() and len(value) <= 120:
                metadata[key] = value
        context = entry.get("context_length")
        if type(context) is int and 0 < context <= 100_000_000:
            metadata["context_length"] = context
        models[name] = {
            "name": name,
            "model": name,
            "provider": provider,
            "source": "local",
            "local": metadata,
            "context_window": metadata.get("context_length"),
            "vision_enabled": False,
            "reasoning_enabled": False,
            "native_tools": False,
        }
    return models


async def _read(client: httpx.AsyncClient, path: str) -> dict[str, Any]:
    async with client.stream("GET", path) as response:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > _MAX_BYTES:
                raise ValueError
            data.extend(chunk)
        payload = json.loads(data)
        if not isinstance(payload, dict) or payload.get("error"):
            raise ValueError
        token = client.headers.get("Authorization", "").removeprefix("Bearer ")
        if token and token in json.dumps(payload):
            # A misconfigured proxy might echo the authorization header into
            # otherwise valid model metadata. Never cache or expose it.
            raise ValueError
        return payload


async def _probe(
    target: LocalEndpoint, transport: httpx.AsyncBaseTransport | None
) -> LocalDiscovery:
    public = _public(target)
    version = None
    try:
        async with httpx.AsyncClient(
            base_url=target.url,
            headers={**target.headers, "Accept-Encoding": "identity"},
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(1.5, connect=0.5),
        ) as client:
            if target.provider == "ollama":
                health = await _read(client, "api/version")
                raw = health.get("version")
                if not isinstance(raw, str) or not re.fullmatch(
                    r"v?\d+\.\d+[\w.+-]{0,64}", raw
                ):
                    raise ValueError
                version = raw
            body = await _read(
                client, "models" if target.provider == "local" else "api/tags"
            )
            models = _models(target.provider, body)
    except LocalEndpointError:
        return LocalDiscovery(
            public, "unauthorized" if target.mode == "cloud" else "incompatible"
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in {401, 403}:
            return LocalDiscovery(
                public, "unauthorized", detected=version is not None, version=version
            )
        return LocalDiscovery(
            public, "unreachable" if status >= 500 else "incompatible"
        )
    except httpx.TimeoutException:
        return LocalDiscovery(public, "timeout")
    except (httpx.RequestError, OSError):
        return LocalDiscovery(public, "unreachable")
    except (ValueError, RecursionError):
        return LocalDiscovery(public, "incompatible")
    return LocalDiscovery(
        public, "ready" if models else "empty", True, True, version, models
    )


async def discover_local(
    provider: str,
    *,
    refresh: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LocalDiscovery:
    """Perform at most one probe, with a wall deadline even for a trickling peer."""
    if provider not in LOCAL_PROVIDERS:
        raise LocalEndpointError("Unknown local inference provider.")
    try:
        target = local_endpoint(provider)
    except LocalEndpointError:
        return LocalDiscovery(None, "invalid_endpoint")
    prior = _cached(target)
    if not target.trusted or (not refresh and prior.state != "unprobed"):
        return prior
    with _LOCK:
        generation = _GENERATION[provider] = _GENERATION.get(provider, 0) + 1
    try:
        result = await asyncio.wait_for(_probe(target, transport), _PROBE_DEADLINE)
    except asyncio.TimeoutError:
        result = LocalDiscovery(_public(target), "timeout")
    try:
        latest = local_endpoint(provider)
    except LocalEndpointError:
        return LocalDiscovery(None, "invalid_endpoint")
    if target.identity != latest.identity or not latest.trusted:
        return _cached(latest)
    with _LOCK:
        if generation != _GENERATION[provider]:
            return _cached(latest)
        expires = time.monotonic() + (_TTL if result.connected else _FAILURE_TTL)
        _CACHE[provider] = (target.identity, expires, result)
    return _cached(latest)


def remember_local_selection(selector: str) -> None:
    """Only persist exact model tags confirmed in a fresh catalog for this target."""
    provider, _, model = selector.partition("/")
    if provider not in LOCAL_PROVIDERS or not model:
        return
    target = local_endpoint(provider)
    result = _cached(target)
    if result.ready and model in result.models:
        select_local_model(target, model)


def local_model_candidates(requested: str, model_configs: Any) -> list[str]:
    """Keep local provider selectors intact, including nested namespace segments."""
    prefix, _, remainder = requested.partition("/")
    if prefix.lower() in LOCAL_PROVIDERS or not remainder:
        return [requested]
    if (
        isinstance(model_configs, dict)
        and remainder in model_configs
        and requested not in model_configs
    ):
        return [remainder, requested]
    return [requested, remainder]
