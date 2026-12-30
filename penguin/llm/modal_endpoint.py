"""Resolve a Modal Proxy Token and its authorized endpoint as one unit."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from threading import RLock
from typing import Any

__all__ = [
    "ModalEndpoint",
    "apply_modal_record",
    "clear_modal_record",
    "modal_credentials",
    "modal_endpoint",
    "modal_record",
    "selected_modal_record",
]

_ENV = {
    "endpoint": "MODAL_ENDPOINT",
    "authMode": "MODAL_AUTH_MODE",
    "model": "MODAL_MODEL",
    "tokenId": "MODAL_PROXY_TOKEN_ID",
    "tokenSecret": "MODAL_PROXY_TOKEN_SECRET",
}
_LOCK = RLock()

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_URL = re.compile(rf"https://(?P<host>(?:{_LABEL}\.)+modal\.direct)(?:/v1)?/?")
_SHARED = re.compile(rf"inference\.(?P<region>{_LABEL})\.modal\.direct")


def modal_endpoint(value: object) -> str:
    """Normalize dashboard URLs without accepting URL credentials or other paths."""
    match = _URL.fullmatch(value.strip().lower()) if isinstance(value, str) else None
    if not match or len(match["host"]) > 253:
        raise ValueError("Use the HTTPS *.modal.direct endpoint root or /v1.")
    return f"https://{match['host']}/v1"


def _token(value: object, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value.strip()):
        raise ValueError(f"Modal auth requires a valid proxy token {name}.")
    return value.strip()


def modal_record(payload: dict[str, Any]) -> dict[str, str]:
    """Validate a complete credential before persisting or applying any part."""
    if payload.get("type") != "modal":
        raise ValueError("Modal requires a Proxy Token pair.")
    endpoint = payload.get("endpoint")
    host = modal_endpoint(endpoint).removeprefix("https://").removesuffix("/v1")
    gateway = _SHARED.fullmatch(host)
    mode = payload.get("authMode", "proxy_token")
    record = {
        "type": "modal",
        "endpoint": str(endpoint).strip(),
        "tokenId": _token(payload.get("tokenId"), "ID"),
        "tokenSecret": _token(payload.get("tokenSecret"), "secret"),
    }
    if mode == "shared_api":
        model = payload.get("model")
        if not gateway or not isinstance(model, str):
            raise ValueError("Configure a regional Modal gateway and MODAL_MODEL.")
        region = re.escape(gateway["region"])
        if model == host or not re.fullmatch(
            rf"{_LABEL}\.{region}\.modal\.direct", model
        ):
            raise ValueError("Use the Modal Model API hostname in the gateway region.")
        record.update(authMode=mode, model=model)
    elif mode != "proxy_token" or gateway:
        raise ValueError(
            "Select proxy_token for an Endpoint or shared_api for a Model API."
        )
    return record


def _environment() -> dict[str, str]:
    with _LOCK:
        return {
            key: os.environ[name] for key, name in _ENV.items() if name in os.environ
        }


def selected_modal_record(saved: dict[str, Any] | None = None) -> dict[str, str] | None:
    """A partial process selection cannot fall through to another saved endpoint."""
    process = _environment()
    source = {"type": "modal", **process} if process else saved
    try:
        return modal_record(source) if source else None
    except ValueError:
        return None


def apply_modal_record(payload: dict[str, Any]) -> None:
    """Publish one complete validated selection to subsequent clients."""
    record = modal_record(payload)
    with _LOCK:
        for key, name in _ENV.items():
            if key in record:
                os.environ[name] = record[key]
            else:
                os.environ.pop(name, None)


def clear_modal_record(payload: dict[str, Any]) -> None:
    """Leave newer process credentials intact when deleting an older record."""
    with _LOCK:
        try:
            record = modal_record(payload)
        except ValueError:
            return
        if selected_modal_record() == record:
            for name in _ENV.values():
                os.environ.pop(name, None)


@dataclass(frozen=True)
class ModalEndpoint:
    """The selected transport target. Do not display the associated credentials."""

    url: str
    mode: str
    model: str | None
    _id: str = field(repr=False)
    _secret: str = field(repr=False)

    @property
    def headers(self) -> dict[str, str]:
        return {"Modal-Key": self._id, "Modal-Secret": self._secret}


def modal_credentials(
    model: str,
    *,
    api_base: str | None = None,
    auth_mode: str | None = None,
    proxy_token_id: str | None = None,
    proxy_token_secret: str | None = None,
) -> ModalEndpoint:
    """Use an explicit pair or an endpoint-bound process pair, never a mixture."""
    explicit = proxy_token_id is not None or proxy_token_secret is not None
    process = _environment()
    endpoint = process.get("endpoint")
    process_mode = process.get("authMode", "proxy_token")
    if explicit:
        endpoint = api_base or endpoint
        mode = auth_mode if auth_mode is not None else "proxy_token"
        bound_model = model
    else:
        if api_base and modal_endpoint(api_base) != modal_endpoint(endpoint):
            raise ValueError("Modal URL does not match the authorized MODAL_ENDPOINT.")
        if auth_mode is not None and auth_mode != process_mode:
            raise ValueError(
                "Modal mode does not match the authorized MODAL_AUTH_MODE."
            )
        mode = process_mode
        bound_model = process.get("model")
        proxy_token_id = process.get("tokenId")
        proxy_token_secret = process.get("tokenSecret")
    record = modal_record(
        {
            "type": "modal",
            "endpoint": endpoint,
            "authMode": mode,
            "model": bound_model,
            "tokenId": proxy_token_id,
            "tokenSecret": proxy_token_secret,
        }
    )
    if mode == "shared_api" and model != record["model"]:
        raise ValueError("Modal model does not match the authorized MODAL_MODEL.")
    return ModalEndpoint(
        modal_endpoint(record["endpoint"]),
        mode,
        record.get("model"),
        record["tokenId"],
        record["tokenSecret"],
    )
