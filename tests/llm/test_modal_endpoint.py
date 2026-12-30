"""Offline authorization and catalog boundaries for Modal Endpoints and Model APIs."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from penguin.config_security import load_env_defaults
from penguin.core_runtime.model_runtime import provider_credential_available
from penguin.llm.adapters.modal import ModalAdapter
from penguin.llm.contracts import LLMProviderError
from penguin.llm.modal_endpoint import modal_credentials, modal_endpoint, modal_record
from penguin.llm.model_config import ModelConfig
from penguin.web.services import provider_credentials as credentials
from penguin.web.services.opencode_provider import _merge_cached_provider_catalog_models

if TYPE_CHECKING:
    from pathlib import Path

_ENDPOINT = "https://demo.us-west.modal.direct"
_GATEWAY = "https://inference.us-west.modal.direct/v1"
_MODEL = "demo.us-west.modal.direct"
_PAIR = {"tokenId": "wk-id", "tokenSecret": "ws-private"}
_SHARED = {
    **_PAIR,
    "type": "modal",
    "authMode": "shared_api",
    "model": _MODEL,
    "endpoint": _GATEWAY,
}
_ENV = (
    "MODAL_AUTH_MODE",
    "MODAL_ENDPOINT",
    "MODAL_MODEL",
    "MODAL_PROXY_TOKEN_ID",
    "MODAL_PROXY_TOKEN_SECRET",
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv(
        "PENGUIN_PROVIDER_CREDENTIALS_STORE", str(tmp_path / "test.json")
    )
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(tmp_path / "auth.json"))


def test_explicit_shared_record_round_trip_and_route_binding() -> None:
    credentials.set_provider_credential("modal", _SHARED)
    assert credentials.get_provider_credential("modal") == _SHARED
    assert credentials.provider_connected("modal")
    credentials.apply_credentials_to_environment("modal", _SHARED)
    config = ModelConfig(model=_MODEL, provider="modal", client_preference="native")
    assert provider_credential_available(config)
    target = modal_credentials(_MODEL)
    assert target.url == _GATEWAY
    assert target.model == _MODEL
    assert target.mode == "shared_api"
    assert target.headers == {"Modal-Key": "wk-id", "Modal-Secret": "ws-private"}
    assert "wk-id" not in repr(target) and "ws-private" not in repr(target)
    assert credentials.get_provider_credential("modal") == _SHARED
    with pytest.raises(ValueError, match="MODAL_MODEL"):
        modal_credentials("other.us-west.modal.direct")
    with pytest.raises(ValueError, match="MODAL_ENDPOINT"):
        modal_credentials(_MODEL, api_base=_ENDPOINT)
    with pytest.raises(ValueError, match="MODAL_AUTH_MODE"):
        modal_credentials(_MODEL, auth_mode="proxy_token")
    assert credentials.remove_provider_credential("modal")
    assert not any(name in os.environ for name in _ENV)


def test_dedicated_legacy_record_and_no_partial_token_composition() -> None:
    legacy = {"type": "modal", "endpoint": _ENDPOINT, **_PAIR}
    credentials.set_provider_credential("modal", legacy)
    assert credentials.get_provider_credential("modal") == legacy
    credentials.apply_credentials_to_environment("modal", legacy)
    assert modal_credentials("moonshotai/Kimi-K3").url == f"{_ENDPOINT}/v1"
    with pytest.raises(ValueError, match="secret"):
        modal_credentials("moonshotai/Kimi-K3", proxy_token_id="another-id")
    with pytest.raises(ValueError, match="ID"):
        modal_credentials("moonshotai/Kimi-K3", proxy_token_secret="another-secret")

    credentials.apply_credentials_to_environment("modal", _SHARED)
    assert credentials.remove_provider_credential("modal")
    assert credentials.get_provider_credential("modal") == _SHARED
    credentials.apply_credentials_to_environment("modal", legacy)
    assert "MODAL_MODEL" not in os.environ
    assert credentials.get_provider_credential("modal") == legacy


@pytest.mark.parametrize("missing", _ENV)
def test_partial_process_config_never_falls_back_to_saved_credentials(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    credentials.set_provider_credential("modal", _SHARED)
    credentials.apply_credentials_to_environment("modal", _SHARED)
    monkeypatch.delenv(missing)
    assert credentials.get_provider_credential("modal") is None
    assert not credentials.provider_connected("modal")
    with pytest.raises(ValueError):
        modal_credentials(_MODEL)


@pytest.mark.parametrize(
    "change",
    [
        {"authMode": "guess"},
        {"authMode": "proxy_token"},
        {"authMode": []},
        {"model": "moonshotai/Kimi-K3"},
        {"model": "inference.us-west.modal.direct"},
        {"model": "demo.eu-west.modal.direct"},
        {"model": "demo.us-west.modal.direct?query"},
        {"endpoint": _ENDPOINT},
        {"tokenId": "id\r\nHeader"},
        {"tokenSecret": "token secret"},
        {"tokenSecret": ""},
        {"type": "api", "key": "ws-private"},
    ],
)
def test_invalid_selection_does_not_replace_the_current_token(
    change: dict[str, Any],
) -> None:
    credentials.apply_credentials_to_environment("modal", _SHARED)
    invalid = {**_SHARED, **change}
    with pytest.raises(ValueError) as error:
        credentials.set_provider_credential("modal", invalid)
    assert "ws-private" not in str(error.value)
    with pytest.raises(ValueError):
        credentials.apply_credentials_to_environment("modal", invalid)
    assert credentials.get_provider_credential("modal") == _SHARED
    assert not credentials.provider_connected("modal", {"modal": invalid})


@pytest.mark.parametrize(
    "url",
    [
        "http://x.modal.direct",
        "https://:@x.modal.direct",
        "https://x.modal.direct:6666",
        "https://x.modal.direct@other.modal.direct",
        "https://x.modal.direct/v1?key=hidden",
        "https://x.modal.direct#hidden",
        "https://x.modal.direct/v1/chat/completions",
        "https://x.modal.direct.evil.example",
        "https://x..modal.direct",
        "https://x.modal.direct/../v1",
        "https://x.modal.direct\\other.modal.direct",
    ],
)
def test_only_dashboard_roots_and_v1_are_accepted(url: str) -> None:
    with pytest.raises(ValueError) as error:
        modal_endpoint(url)
    assert url not in str(error.value)


def test_project_env_does_not_select_a_token_or_endpoint(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(f"{name}=overridden" for name in _ENV), encoding="utf-8"
    )
    load_env_defaults(str(dotenv))
    assert not any(name in os.environ for name in _ENV)


def test_shared_catalog_is_bound_to_the_exact_authorized_model() -> None:
    records = {"modal": modal_record(_SHARED)}
    configured = {"modal": {"unrelated": {"native_tools": True}}}
    merged = _merge_cached_provider_catalog_models(configured, records)
    assert set(merged["modal"]) == {_MODEL}
    assert merged["modal"][_MODEL]["native_tools"] is False
    assert merged["modal"][_MODEL]["reasoning_enabled"] is False
    assert set(configured["modal"]) == {"unrelated"}
    assert "ws-private" not in str(merged)


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_wire_sends_only_the_bound_proxy_pair(
    shared: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-key")
    monkeypatch.setenv("OPENAI_ORG_ID", "unrelated-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "unrelated-project")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Custom: unrelated-custom")
    monkeypatch.setenv("OPENROUTER_API_KEY", "unrelated-router")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid:123")
    model = _MODEL if shared else "moonshotai/Kimi-K3"
    record = _SHARED if shared else {"type": "modal", "endpoint": _ENDPOINT, **_PAIR}
    credentials.apply_credentials_to_environment("modal", record)
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "id": "completion-one",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
            },
        )

    adapter = ModalAdapter(
        ModelConfig(model=model, provider="modal", client_preference="native"),
        http_transport=httpx.MockTransport(handle),
    )
    messages = [{"role": "user", "content": "hi"}]
    try:
        prepared = await adapter.prepare_request(messages)
        assert "ws-private" not in repr(prepared)
        assert "ws-private" not in str(prepared.to_dict())
        assert await adapter.get_response(messages) == "ok"
        if shared:
            with pytest.raises(LLMProviderError):
                await adapter.get_response(messages, extra_body={"model": "other"})
    finally:
        await adapter.client.close()
    assert len(seen) == 1
    request = seen[0]
    assert str(request.url) == f"{modal_endpoint(record['endpoint'])}/chat/completions"
    assert request.headers["Modal-Key"] == "wk-id"
    assert request.headers["Modal-Secret"] == "ws-private"
    assert not {"authorization", "http-referer", "x-title"}.intersection(
        request.headers
    )
    assert "unrelated" not in repr(request.headers)
    assert b"ws-private" not in request.content
    assert json.loads(request.content)["model"] == model


@pytest.mark.asyncio
async def test_redirects_are_never_followed_with_modal_credentials() -> None:
    seen = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(
            307, headers={"Location": "https://other.modal.direct/v1"}
        )

    adapter = ModalAdapter(
        ModelConfig(
            model=_MODEL,
            provider="modal",
            client_preference="native",
            api_base=_GATEWAY,
        ),
        auth_mode="shared_api",
        proxy_token_id="wk-id",
        proxy_token_secret="ws-private",
        http_transport=httpx.MockTransport(redirect),
    )
    try:
        with pytest.raises(LLMProviderError):
            await adapter.get_response([{"role": "user", "content": "hi"}])
    finally:
        await adapter.client.close()
    assert seen == ["inference.us-west.modal.direct"]
