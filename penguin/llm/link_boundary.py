"""Keep legacy Link attribution and credentials off generic provider routes."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["is_link_endpoint", "reject_link_credentials"]

_LINK_SECRETS = (
    "LINK_API_KEY",
    "LINK_INFERENCE_API_KEY",
    "LINK_INFERENCE_SERVICE_TOKEN",
    "LINK_INFERENCE_RUNTIME_TOKEN",
    "LINK_INTERNAL_SERVICE_SECRET",
)
_ERROR = "Use the first-class LinkProvider for Link-managed inference."


def is_link_endpoint(raw: str | None) -> bool:
    """Match configured brokers, reserved Link hosts and the local legacy URL."""
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid provider endpoint.") from None
    if host in {"127.0.0.1", "localhost", "::1"} and port == 3001:
        return True
    if host == "linkplatform.ai" or host.endswith(".linkplatform.ai"):
        return True
    if "link" in host.split(".") or host.startswith("link-"):
        return True
    for name in ("LINK_INFERENCE_BASE_URL", "LINK_INFERENCE_URL"):
        configured = os.getenv(name)
        if not configured:
            continue
        try:
            broker = urlsplit(configured)
            if host == broker.hostname and port == broker.port:
                return True
        except ValueError:
            continue
    return False


def reject_link_credentials(
    *,
    endpoint: str | None = None,
    api_key: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> None:
    """Reject known broker credentials including opaque configured service keys."""
    if is_link_endpoint(endpoint):
        raise ValueError(_ERROR)
    values = [api_key or ""]
    if headers:
        for name, value in headers.items():
            if str(name).strip().casefold().startswith("x-link-"):
                raise ValueError(_ERROR)
            values.append(str(value))
    secrets = {key for name in _LINK_SECRETS if (key := os.getenv(name))}
    for value in values:
        for token in value.split():
            if token in secrets or token.casefold().startswith(
                ("sk-link-", "lk-run-", "link-proxy-placeholder")
            ):
                raise ValueError(_ERROR)
