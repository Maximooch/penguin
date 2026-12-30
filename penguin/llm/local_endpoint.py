"""User-owned targets for local inference. No workspace or HTTP URL overrides."""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "LOCAL_PROVIDERS",
    "LocalEndpoint",
    "LocalEndpointError",
    "local_endpoint",
    "normalize_endpoint",
    "resolve_local_selector",
    "save_endpoint",
    "select_local_model",
    "validate_local_model",
]

_DEFAULTS = {
    "ollama": "http://localhost:11434",
    "local": "http://localhost:1234/v1",
    "ollama_cloud": "https://ollama.com",
}
LOCAL_PROVIDERS = frozenset(_DEFAULTS)
_ENV = {"ollama": "OLLAMA_HOST", "local": "PENGUIN_LOCAL_ENDPOINT"}


class LocalEndpointError(ValueError):
    """A configuration error whose message is safe to return to a caller."""


def normalize_endpoint(provider: str, value: str) -> str:
    """Validate an HTTP root without credentials, routing ambiguity or query keys."""
    if provider not in LOCAL_PROVIDERS:
        raise LocalEndpointError("Unknown local inference provider.")
    if (
        not isinstance(value, str)
        or not value
        or re.search(r"[\x00-\x20\\?#@%]", value)
    ):
        raise LocalEndpointError(
            "Use an HTTP(S) endpoint without credentials or query parameters."
        )
    try:
        parts = urlsplit(value)
        port = parts.port
        host = parts.hostname or ""
    except ValueError:
        raise LocalEndpointError("Invalid local server host or port.") from None
    if (
        parts.scheme not in {"http", "https"}
        or not host
        or port == 0
        or parts.netloc.endswith(":")
        or not re.fullmatch(r"[a-zA-Z0-9.:\-]+", host)
        or not re.fullmatch(r"[/a-zA-Z0-9_.~-]*", parts.path)
        or any(segment in {".", ".."} for segment in parts.path.split("/"))
    ):
        raise LocalEndpointError("Use a valid HTTP(S) server URL.")
    if ":" in host:
        host = f"[{host}]"
    authority = f"{host}:{port}" if port else host
    path = parts.path.rstrip("/")
    if provider == "local" and not path:
        path = "/v1"
    url = f"{parts.scheme}://{authority}{path}"
    if provider == "ollama_cloud" and url != _DEFAULTS["ollama_cloud"]:
        raise LocalEndpointError("The Ollama Cloud endpoint is fixed.")
    if provider != "ollama_cloud" and host.rstrip(".") in {
        "ollama.com",
        "api.ollama.com",
    }:
        raise LocalEndpointError("Select Ollama Cloud explicitly for hosted inference.")
    return url


def _loopback(url: str) -> bool:
    host = urlsplit(url).hostname
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def resolve_local_selector(
    provider: str | None, model: str | None
) -> tuple[str, str] | None:
    """Honor explicit local selectors before applying inherited cloud defaults."""
    value = str(model or "").strip()
    prefix, separator, tag = value.partition("/")
    if separator and prefix.lower() in LOCAL_PROVIDERS:
        return prefix.lower(), validate_local_model(prefix.lower(), tag)
    pid = str(provider or "").strip().lower()
    if pid not in LOCAL_PROVIDERS:
        return None
    if not value:
        value = local_endpoint(pid).selected_model or ""
    return pid, validate_local_model(pid, value) if value else ""


def validate_local_model(provider: str, model: str) -> str:
    """Preserve namespaces and tags, rejecting implicit cloud models."""
    if (
        not isinstance(model, str)
        or not model
        or len(model) > 512
        or model != model.strip()
        or re.search(r"[\x00-\x1f\x7f]", model)
    ):
        raise LocalEndpointError("Choose a valid installed model identifier.")
    if provider == "ollama" and model.lower().endswith((":cloud", "-cloud")):
        raise LocalEndpointError("Select Ollama Cloud explicitly for a cloud model.")
    return model


@dataclass(frozen=True)
class LocalEndpoint:
    """An immutable target. Bearer credentials never appear in its representation."""

    provider: str
    url: str
    source: str
    trusted: bool
    selected_model: str | None = None
    _token: str = field(default="", repr=False)

    @property
    def mode(self) -> str:
        if self.provider == "ollama_cloud":
            return "cloud"
        return "local" if _loopback(self.url) else "remote"

    @property
    def warnings(self) -> list[str]:
        warnings = []
        if self.mode != "local":
            warnings.append("This server receives prompts and workspace context.")
            if self.url.startswith("http://"):
                warnings.append("Plain HTTP sends this content without encryption.")
        return warnings

    @property
    def identity(self) -> tuple[str, str, str]:
        """Invalidate cached discovery on host changes and credential rotation."""
        return self.provider, self.url, sha256(self._token.encode()).hexdigest()

    @property
    def headers(self) -> dict[str, str]:
        if not self.trusted:
            raise LocalEndpointError(
                "Confirm this remote endpoint with Penguin local setup first."
            )
        if self.mode == "cloud" and not self._token:
            raise LocalEndpointError("Connect an Ollama Cloud API key first.")
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}


def _path() -> Path:
    return Path.home() / ".config" / "penguin" / "providers" / "local.json"


def _read() -> dict[str, Any]:
    try:
        records = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise LocalEndpointError(
            "Unable to read Penguin local server settings."
        ) from None
    if not isinstance(records, dict):
        raise LocalEndpointError("Invalid Penguin local server settings.")
    return records


def local_endpoint(
    provider: str,
    *,
    api_base: str | None = None,
    credentials: dict[str, dict[str, Any]] | None = None,
) -> LocalEndpoint:
    """Resolve user settings, then an environment hint, then a loopback default.

    An explicit SDK api_base is allowed only on loopback or at the user's
    confirmed endpoint. It never gains another target's credential.
    """
    if provider not in LOCAL_PROVIDERS:
        raise LocalEndpointError("Unknown local inference provider.")
    saved = _read().get(provider, {})
    if not isinstance(saved, dict):
        raise LocalEndpointError("Invalid Penguin local server settings.")
    hint = os.getenv(_ENV[provider], "").strip() if provider in _ENV else ""
    if hint and "://" not in hint:
        hint = "http://" + hint
    if api_base:
        raw, source = api_base, "explicit"
    elif saved.get("endpoint"):
        raw, source = saved["endpoint"], "config"
    elif hint:
        raw, source = hint, "env"
    else:
        raw, source = _DEFAULTS[provider], "default"
    url = normalize_endpoint(provider, raw)
    matches = url == saved.get("endpoint")
    trusted = _loopback(url) or (matches and saved.get("trusted") is True)
    selected = saved.get("model") if matches else None
    if selected is not None:
        validate_local_model(provider, selected)
    token = ""
    if matches and trusted:
        if credentials is None:
            from penguin.web.services.provider_credentials import (
                get_provider_credential,
            )

            record = get_provider_credential(provider) or {}
        else:
            record = credentials.get(provider) or {}
        if record.get("type") == "api" and record.get("endpoint") == url:
            key = record.get("key")
            if not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key):
                raise LocalEndpointError("Replace the invalid local server credential.")
            if not _loopback(url) and url.startswith("http://"):
                raise LocalEndpointError(
                    "Use HTTPS before adding a remote server credential."
                )
            token = key
    return LocalEndpoint(provider, url, source, trusted, selected, token)


def _save(
    provider: str, record: dict[str, Any], *, expected: LocalEndpoint | None = None
) -> None:
    from penguin.system.atomic_storage import atomic_write_text, interprocess_lock

    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_lock(path.with_suffix(".lock")):
        if (
            expected is not None
            and local_endpoint(provider).identity != expected.identity
        ):
            raise LocalEndpointError(
                "The endpoint changed. Refresh before selecting a model."
            )
        records = _read()
        records[provider] = record
        atomic_write_text(path, json.dumps(records, indent=2) + "\n")


def save_endpoint(
    provider: str,
    url: str,
    *,
    trust_remote: bool = False,
    trust_plaintext: bool = False,
) -> LocalEndpoint:
    """Record a user-approved URL locally. Never expose this as a web URL setter."""
    url = normalize_endpoint(provider, url)
    if not _loopback(url):
        if not trust_remote:
            raise LocalEndpointError(
                "Remote servers receive prompts and workspace context. "
                "Confirm remote access first."
            )
        if url.startswith("http://") and not trust_plaintext:
            raise LocalEndpointError(
                "Plain HTTP exposes prompts in transit. Confirm plaintext separately."
            )
    prior = _read().get(provider)
    record: dict[str, Any] = {"endpoint": url, "trusted": True}
    if isinstance(prior, dict) and prior.get("endpoint") == url and prior.get("model"):
        record["model"] = prior["model"]
    _save(provider, record)
    return local_endpoint(provider)


def select_local_model(endpoint: LocalEndpoint, model: str) -> None:
    """Persist an exact, previously discovered model separately from its token."""
    if not endpoint.trusted:
        raise LocalEndpointError("Confirm the local inference endpoint first.")
    _save(
        endpoint.provider,
        {
            "endpoint": endpoint.url,
            "trusted": True,
            "model": validate_local_model(endpoint.provider, model),
        },
        expected=endpoint,
    )
