"""Tests for OpenCode-compatible config/provider/auth routes."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from penguin.system.execution_context import get_current_execution_context
from penguin.web import routes as routes_module
from penguin.web.routes import (
    MessageRequest,
    ProviderOAuthAuthorizeRequest,
    ProviderOAuthCallbackRequest,
    api_auth_remove,
    api_auth_set,
    api_config_get,
    api_config_providers,
    api_config_update,
    api_instance_dispose,
    api_link_capabilities,
    api_provider_auth,
    api_provider_list,
    api_provider_oauth_authorize,
    api_provider_oauth_callback,
    handle_chat_message,
    opencode_auth_remove,
    opencode_auth_set,
    opencode_config_get,
    opencode_config_providers,
    opencode_config_update,
    opencode_instance_dispose,
    opencode_provider_auth,
    opencode_provider_list,
    opencode_provider_oauth_authorize,
    opencode_provider_oauth_callback,
)
from penguin.web.services import (
    opencode_provider as provider_service,
    provider_catalog,
)
from penguin.web.services import provider_auth
from penguin.web.services.opencode_provider import get_provider_auth_records

if TYPE_CHECKING:
    from pathlib import Path


def _api_request(*, api_key: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/chat/message",
            "headers": [(b"x-api-key", api_key.encode())],
        }
    )


class _Core:
    def __init__(self, workspace: Path) -> None:
        self.runtime_config = SimpleNamespace(
            workspace_root=str(workspace),
            project_root=str(workspace),
            active_root=str(workspace),
        )
        self.config = SimpleNamespace(
            model_configs={
                "openai/gpt-5": {
                    "provider": "openai",
                    "model": "gpt-5",
                    "max_output_tokens": 8192,
                    "context_window": 128000,
                },
                "openai/gpt-5-codex": {
                    "provider": "openrouter",
                    "model": "openai/gpt-5-codex",
                    "max_output_tokens": 8192,
                    "context_window": 128000,
                },
            }
        )
        self.model_config = SimpleNamespace(
            provider="openrouter",
            client_preference="openrouter",
            api_key=None,
        )
        self.conversation_manager = SimpleNamespace(current_agent_id="default")
        self._current_model = {
            "provider": "openrouter",
            "model": "openai/gpt-5-codex",
            "client_preference": "openrouter",
            "max_output_tokens": 8192,
            "context_window": 128000,
        }
        self._load_model_success = True
        self.loaded_model: str | None = None
        self.refresh_api_client_calls = 0

    def get_current_model(self) -> dict[str, Any]:
        return dict(self._current_model)

    async def load_model(self, model_id: str) -> bool:
        self.loaded_model = model_id
        if not self._load_model_success:
            return False

        provider = model_id.split("/", 1)[0] if "/" in model_id else "openrouter"
        model = model_id.split("/", 1)[1] if "/" in model_id else model_id
        self._current_model["provider"] = provider
        self._current_model["model"] = model
        self.model_config.provider = provider
        self.model_config.client_preference = (
            "native" if provider in {"openai", "anthropic"} else "openrouter"
        )
        return True

    def set_active_agent(self, agent_id: str) -> None:
        self.conversation_manager.current_agent_id = agent_id

    def refresh_api_client(self) -> None:
        self.refresh_api_client_calls += 1


@pytest.mark.asyncio
async def test_config_get_and_update(tmp_path: Path) -> None:
    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    before = await opencode_config_get(core=typed_core)
    assert before["model"] == "openrouter/openai/gpt-5-codex"
    assert before["default_agent"] == "default"

    updated = await opencode_config_update(
        config={"model": "openai/gpt-5", "default_agent": "builder"},
        core=typed_core,
    )
    assert core.loaded_model == "openai/gpt-5"
    assert updated["model"] == "openai/gpt-5"
    assert updated["default_agent"] == "builder"


@pytest.mark.asyncio
async def test_config_update_returns_400_when_model_switch_fails(
    tmp_path: Path,
) -> None:
    core = _Core(tmp_path)
    core._load_model_success = False
    typed_core = cast(Any, core)

    with pytest.raises(HTTPException) as exc:
        await opencode_config_update(config={"model": "openai/gpt-5"}, core=typed_core)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_chat_message_model_load_failure_surfaces_reason(
    tmp_path: Path,
) -> None:
    class _ChatCore(_Core):
        async def load_model(self, model_id: str) -> bool:
            self.loaded_model = model_id
            self._last_model_load_error = "Native anthropic model lookup failed"
            return False

    core = _ChatCore(tmp_path)
    typed_core = cast(Any, core)

    request = MessageRequest(
        text="hello",
        model="anthropic/claude-3-7-sonnet-latest",
        directory=str(tmp_path),
    )

    with pytest.raises(HTTPException) as exc:
        await handle_chat_message(request=request, core=typed_core)

    assert exc.value.status_code == 400
    assert "Failed to load model 'anthropic/claude-3-7-sonnet-latest'" in str(
        exc.value.detail
    )
    assert "Native anthropic model lookup failed" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_chat_message_rejects_cross_user_subscription_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    core = _Core(tmp_path)
    request = MessageRequest(
        text="hello",
        model="gpt-5.4",
        directory=str(tmp_path),
        external_subscription_execution={
            "protocol_version": 1,
            "owner_user_id": "user-a",
            "user_id": "user-b",
            "actor_user_id": "user-b",
            "credential_owner_type": "user",
            "credential_owner_id": "user-a",
            "workspace_id": "workspace-a",
            "agent_id": "agent-a",
            "run_id": "run-a",
            "issued_at": "2099-01-01T00:00:00Z",
            "expires_at": "2099-01-01T00:05:00Z",
            "requested_model_id": "gpt-5.4",
            "agent_runtime": "penguin",
            "provider": "openai",
            "inference_transport": "codex_responses_compat",
            "execution_source": "local_penguin",
            "provider_state_owner": "user_owned",
            "credential_custodian": "local_penguin",
            "settlement_mode": "subscription_quota",
            "usage_authority": "local_runtime_observed",
            "integration_support": "ecosystem_compatible",
            "allow_fallback_to_link_gateway": False,
            "authority_signature_version": 1,
            "authority_signature": (
                "e3586ef6e9e08d53f3a71cc034df5196"
                "e7f90e1ed15852899fa27833e21cc88c"
            ),
        },
    )

    with pytest.raises(HTTPException) as exc:
        await handle_chat_message(
            request=request,
            core=cast(Any, core),
            http_request=_api_request(api_key="link-service-secret"),
        )

    assert exc.value.status_code == 400
    assert "owning Link user" in str(exc.value.detail)


def test_chat_message_rejects_link_authority_from_ordinary_api_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    monkeypatch.setenv("PENGUIN_API_KEYS", "ordinary-client-secret")
    app = FastAPI()
    app.include_router(routes_module.router)
    previous_core = getattr(routes_module.router, "core", None)
    routes_module.router.core = _Core(tmp_path)
    payload = {
        "text": "hello",
        "model": "openai/gpt-5.4-nano",
        "link_execution": {
            "workspace_id": "workspace-1",
            "user_id": "user-1",
            "session_id": "session-1",
            "agent_id": "agent-1",
            "run_id": "run-1",
            "requested_model_id": "openai/gpt-5.4-nano",
            "max_output_tokens": 16_384,
            "execution_source": "link_gateway",
            "provider_state_owner": "link_managed",
            "settlement_mode": "debit_link_credits",
            "allow_fallback_to_link_gateway": False,
        },
    }

    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/v1/chat/message",
                headers={"X-API-Key": "ordinary-client-secret"},
                json=payload,
            )
    finally:
        routes_module.router.core = previous_core

    assert response.status_code == 403
    assert (
        response.json()["detail"]
        == "Link execution requires the dedicated Link service credential."
    )


@pytest.mark.asyncio
async def test_link_service_credential_cannot_run_chat_without_execution_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    http_request = _api_request(api_key="link-service-secret")
    http_request.state.auth_method = "link_service"

    with pytest.raises(HTTPException) as raised:
        await handle_chat_message(
            request=MessageRequest(text="ordinary chat"),
            core=cast(Any, _Core(tmp_path)),
            http_request=http_request,
        )

    assert raised.value.status_code == 403
    assert raised.value.detail == (
        "The Link execution credential requires an execution descriptor "
        "or an assignment approval policy."
    )


@pytest.mark.asyncio
async def test_assignment_policy_requires_link_service_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    with pytest.raises(HTTPException) as raised:
        await handle_chat_message(
            request=MessageRequest(
                text="assignment",
                approval_policy={"shell": "deny"},
            ),
            core=cast(Any, _Core(tmp_path)),
            http_request=_api_request(api_key="ordinary-client-secret"),
        )
    assert raised.value.status_code == 403


@pytest.mark.asyncio
async def test_assignment_policy_uses_local_inference_with_link_service_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    observed: list[dict[str, Any]] = []

    class _AssignmentCore(_Core):
        async def process(self, **_kwargs: Any) -> dict[str, Any]:
            execution_context = get_current_execution_context()
            assert execution_context is not None
            observed.append(execution_context.as_dict())
            return {"assistant_response": "assignment response", "action_results": []}

    core = _AssignmentCore(tmp_path)
    request = MessageRequest(
        text="assignment",
        approval_policy={"shell": "deny"},
    )
    response = await handle_chat_message(
        request=request,
        core=cast(Any, core),
        http_request=_api_request(api_key="link-service-secret"),
    )
    assert response["response"] == "assignment response"
    assert observed[0]["approval_policy"] == request.approval_policy


@pytest.mark.asyncio
async def test_link_capabilities_reject_ordinary_api_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    monkeypatch.setenv("PENGUIN_API_KEYS", "ordinary-client-secret")

    with pytest.raises(HTTPException) as raised:
        await api_link_capabilities(
            http_request=_api_request(api_key="ordinary-client-secret")
        )

    assert raised.value.status_code == 403


@pytest.mark.asyncio
async def test_chat_message_resolves_subscription_model_through_openai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    resolved_models: list[str | None] = []
    observed_permission_contexts: list[dict[str, Any]] = []
    emitted_events: list[tuple[str, dict[str, Any]]] = []

    async def capture_event(
        _core: Any,
        event_type: str,
        properties: dict[str, Any],
    ) -> None:
        emitted_events.append((event_type, properties))

    class _SubscriptionCore(_Core):
        async def resolve_request_runtime(
            self, model_id: str | None
        ) -> tuple[Any, Any]:
            resolved_models.append(model_id)
            return (
                SimpleNamespace(provider="openai", model="gpt-5.6-luna"),
                SimpleNamespace(),
            )

        async def process(self, **_kwargs: Any) -> dict[str, Any]:
            execution_context = get_current_execution_context()
            assert execution_context is not None
            observed_permission_contexts.append(execution_context.as_dict())
            return {
                "assistant_response": "hello from the subscription",
                "action_results": [],
            }

    monkeypatch.setattr(
        routes_module,
        "validate_external_subscription_execution",
        lambda _execution, _model, _secret: None,
    )
    monkeypatch.setattr(routes_module, "emit_opencode_event", capture_event)
    request = MessageRequest(
        text="hello",
        model="gpt-5.6-luna",
        directory=str(tmp_path),
        streaming=False,
        external_subscription_execution={
            "protocol_version": 1,
            "owner_user_id": "user-a",
            "user_id": "user-a",
            "actor_user_id": "user-a",
            "credential_owner_type": "user",
            "credential_owner_id": "user-a",
            "workspace_id": "workspace-a",
            "agent_id": "agent-a",
            "run_id": "run-a",
            "issued_at": "2099-01-01T00:00:00Z",
            "expires_at": "2099-01-01T00:05:00Z",
            "requested_model_id": "gpt-5.6-luna",
            "agent_runtime": "penguin",
            "provider": "openai",
            "inference_transport": "codex_responses_compat",
            "execution_source": "local_penguin",
            "provider_state_owner": "user_owned",
            "credential_custodian": "local_penguin",
            "settlement_mode": "subscription_quota",
            "usage_authority": "local_runtime_observed",
            "integration_support": "ecosystem_compatible",
            "allow_fallback_to_link_gateway": False,
            "authority_signature_version": 1,
            "authority_signature": "verified-by-test-double",
        },
        permission_mode="read_only",
        approval_policy={
            "shell": "deny",
            "fileWrite": "deny",
            "fileDelete": "deny",
            "gitPush": "deny",
            "network": "deny",
            "secrets": "deny",
            "allowLists": {},
        },
    )

    response = await handle_chat_message(
        request=request,
        core=cast(Any, _SubscriptionCore(tmp_path)),
        http_request=_api_request(api_key="link-service-secret"),
    )

    assert response["response"] == "hello from the subscription"
    assert resolved_models == ["openai/gpt-5.6-luna"]
    assert len(observed_permission_contexts) == 1
    assert observed_permission_contexts[0]["permission_mode"] == "read_only"
    assert observed_permission_contexts[0]["approval_policy"] == request.approval_policy
    assert emitted_events == [
        (
            "link.execution.authorized",
            {
                "sessionID": response["session_id"],
                "execution": response["execution"],
            },
        )
    ]


@pytest.mark.asyncio
async def test_config_providers_and_auth_methods(tmp_path: Path) -> None:
    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    providers = await opencode_config_providers(core=typed_core)
    ids = {item["id"] for item in providers["providers"]}
    assert "openrouter" in ids
    assert "openai" in ids

    methods = await opencode_provider_auth(core=typed_core)
    openai_types = [item["type"] for item in methods["openai"]]
    assert openai_types == ["oauth", "oauth", "api"]
    openai_labels = [item["label"] for item in methods["openai"]]
    assert openai_labels == [
        "ChatGPT Pro/Plus (browser)",
        "ChatGPT Pro/Plus (headless)",
        "Manually enter API key",
    ]


@pytest.mark.asyncio
async def test_workspace_only_core_exposes_connectable_provider_roster(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provider_service, "get_provider_credentials", lambda: {})
    monkeypatch.setattr(provider_service, "env_connected_provider_ids", lambda: set())
    monkeypatch.setattr(provider_service, "provider_connected", lambda *_args: False)
    monkeypatch.setattr(provider_service, "load_config", lambda: {})
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda *_args, **_kwargs: False,
    )

    core = _Core(tmp_path)
    core.config.model_configs = {}
    core._current_model = {"provider": "", "model": ""}
    typed_core = cast(Any, core)

    config_payload = await opencode_config_providers(core=typed_core)
    provider_payload = await opencode_provider_list(core=typed_core)

    config_ids = {item["id"] for item in config_payload["providers"]}
    provider_ids = {item["id"] for item in provider_payload["all"]}
    expected = {"openai", "anthropic", "openrouter", "google", "ollama"}

    assert expected <= config_ids
    assert expected <= provider_ids
    assert provider_payload["connected"] == []


@pytest.mark.asyncio
async def test_config_payload_canonicalizes_unqualified_current_model(
    tmp_path: Path,
) -> None:
    core = _Core(tmp_path)
    core._current_model["provider"] = "openai"
    core._current_model["model"] = "gpt-5"
    typed_core = cast(Any, core)

    config = await opencode_config_get(core=typed_core)
    assert config["model"] == "openai/gpt-5"

    providers = await opencode_config_providers(core=typed_core)
    assert providers["default"]["openai"] == "gpt-5"


@pytest.mark.asyncio
async def test_config_providers_use_provider_local_model_ids(
    tmp_path: Path,
) -> None:
    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    providers = await opencode_config_providers(core=typed_core)
    openai = next(item for item in providers["providers"] if item["id"] == "openai")
    openrouter = next(
        item for item in providers["providers"] if item["id"] == "openrouter"
    )

    assert "gpt-5" in openai["models"]
    assert "openai/gpt-5" not in openai["models"]
    assert "openai/gpt-5-codex" in openrouter["models"]
    assert providers["default"]["openrouter"] == "openai/gpt-5-codex"


@pytest.mark.asyncio
async def test_provider_payloads_expose_backend_catalog_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        provider_service,
        "get_provider_credentials",
        lambda: {"openrouter": {"type": "api", "key": "sk-or-v1-fixture"}},
    )

    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    config_payload = await opencode_config_providers(core=typed_core)
    openrouter = next(
        item for item in config_payload["providers"] if item["id"] == "openrouter"
    )
    assert openrouter["connected"] is True
    assert openrouter["catalog"] == {
        "connected": True,
        "model_count": 1,
        "refresh_scheduled": True,
        "source": "config",
        "sparse": True,
        "state": "sparse",
    }

    provider_payload = await opencode_provider_list(core=typed_core)
    openrouter_provider = next(
        item for item in provider_payload["all"] if item["id"] == "openrouter"
    )
    assert openrouter_provider["connected"] is True
    assert openrouter_provider["source"] == "config"
    assert openrouter_provider["catalog"]["state"] == "sparse"
    assert openrouter_provider["catalog"]["model_count"] == 1
    assert openrouter_provider["catalog"]["refresh_scheduled"] is True


@pytest.mark.asyncio
async def test_provider_payloads_report_refresh_in_flight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        provider_service,
        "_PROVIDER_CATALOG_REFRESH_IN_FLIGHT",
        True,
    )

    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    config_payload = await opencode_config_providers(core=typed_core)
    provider_payload = await opencode_provider_list(core=typed_core)

    openrouter_config = next(
        item for item in config_payload["providers"] if item["id"] == "openrouter"
    )
    openrouter_provider = next(
        item for item in provider_payload["all"] if item["id"] == "openrouter"
    )
    assert openrouter_config["catalog"]["refresh_scheduled"] is True
    assert openrouter_provider["catalog"]["refresh_scheduled"] is True


@pytest.mark.asyncio
async def test_config_get_includes_runtime_and_reasoning_metadata(
    tmp_path: Path,
) -> None:
    class _Runtime:
        execution_mode = "project"
        active_root = str(tmp_path)
        project_root = str(tmp_path)
        workspace_root = str(tmp_path)

        def to_dict(self) -> dict[str, Any]:
            return {
                "project_root": str(tmp_path),
                "workspace_root": str(tmp_path),
                "execution_mode": "project",
                "active_root": str(tmp_path),
                "security_mode": "workspace",
                "security_enabled": True,
            }

    core = _Core(tmp_path)
    typed_core = cast(Any, core)
    typed_core.runtime_config = _Runtime()
    typed_core.model_config = SimpleNamespace(
        provider="openrouter",
        api_key=None,
        reasoning_enabled=True,
        reasoning_effort="high",
        reasoning_max_tokens=2048,
        reasoning_exclude=False,
        supports_reasoning=True,
        vision_enabled=True,
    )

    config = await opencode_config_get(core=typed_core)
    assert config["reasoning"]["enabled"] is True
    assert config["reasoning"]["effort"] == "high"
    assert config["reasoning"]["max_tokens"] == 2048
    assert config["reasoning"]["supported"] is True
    assert config["penguin"]["security_mode"] == "workspace"
    assert (
        config["penguin"]["current_model"]["qualified"]
        == "openrouter/openai/gpt-5-codex"
    )


@pytest.mark.asyncio
async def test_config_payload_qualifies_gateway_model_with_provider_prefix(
    tmp_path: Path,
) -> None:
    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    config = await opencode_config_get(core=typed_core)
    assert config["model"] == "openrouter/openai/gpt-5-codex"


@pytest.mark.asyncio
async def test_config_update_accepts_provider_qualified_model_selector(
    tmp_path: Path,
) -> None:
    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    updated = await opencode_config_update(
        config={"model": "openrouter/openai/gpt-5-codex"},
        core=typed_core,
    )
    assert core.loaded_model == "openai/gpt-5-codex"
    assert updated["model"].endswith("openai/gpt-5-codex")


@pytest.mark.asyncio
async def test_provider_list_does_not_infer_reachability_from_ollama_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")

    core = _Core(tmp_path)
    core.config.model_configs = {}
    core._current_model = {
        "provider": "openai",
        "model": "gpt-5",
        "client_preference": "native",
    }
    typed_core = cast(Any, core)

    providers = await opencode_provider_list(core=typed_core)
    all_ids = {item["id"] for item in providers["all"]}
    assert "ollama" in all_ids
    assert "ollama" not in providers["connected"]
    ollama = next(item for item in providers["all"] if item["id"] == "ollama")
    assert ollama["local"]["state"] == "unprobed"


@pytest.mark.asyncio
async def test_provider_payloads_do_not_fetch_catalogs_on_request_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    openrouter_cache = cast(Any, getattr(provider_service, "_OPENROUTER_CATALOG_CACHE"))
    openrouter_cache["fetched_at"] = 0.0
    openrouter_cache["models"] = {}
    models_dev_cache = cast(Any, getattr(provider_catalog, "_MODELS_DEV_CACHE"))
    models_dev_cache["fetched_at"] = 0.0
    models_dev_cache["providers"] = {}
    codex_cache = cast(Any, getattr(provider_catalog, "_OPENAI_CODEX_MODELS_CACHE"))
    codex_cache["fetched_at"] = 0.0
    codex_cache["cache_key"] = ""
    codex_cache["models"] = {}

    def fail_catalog_fetch(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("catalog fetch must not run on provider request path")

    scheduled: list[dict[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        provider_service, "_openrouter_catalog_models", fail_catalog_fetch
    )
    monkeypatch.setattr(
        provider_service, "models_dev_provider_models", fail_catalog_fetch
    )
    monkeypatch.setattr(
        provider_service, "codex_oauth_provider_models", fail_catalog_fetch
    )
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda auth_records: scheduled.append(auth_records) is None,
    )
    monkeypatch.setattr(
        provider_service,
        "get_provider_credentials",
        lambda: {
            "openrouter": {"type": "api", "key": "sk-or-v1-cold"},
            "openai": {
                "type": "oauth",
                "access": "access-token",
                "accountId": "acct_123",
            },
        },
    )

    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    providers_payload = await opencode_config_providers(core=typed_core)
    provider_payload = await opencode_provider_list(core=typed_core)

    provider_ids = {item["id"] for item in providers_payload["providers"]}
    list_ids = {item["id"] for item in provider_payload["all"]}
    assert "openrouter" in provider_ids
    assert "openrouter" in list_ids
    assert len(scheduled) == 2


@pytest.mark.asyncio
async def test_openrouter_catalog_expands_provider_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / "provider_auth_openrouter_catalog.json"
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(store_path))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    cache = cast(Any, getattr(provider_service, "_OPENROUTER_CATALOG_CACHE"))
    cache["fetched_at"] = 0.0
    cache["models"] = {}

    class _CatalogResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "data": [
                    {
                        "id": "openai/gpt-5-mini",
                        "name": "GPT-5 Mini",
                        "context_length": 256000,
                        "created": 1720000000,
                        "pricing": {
                            "prompt": "0.00000125",
                            "completion": "0.00001",
                            "input_cache_read": "0.000000125",
                            "input_cache_write": "0.00000125",
                        },
                        "architecture": {"input_modalities": ["text", "image"]},
                        "top_provider": {"max_completion_tokens": 32768},
                    }
                ]
            }

    class _CatalogClient:
        def __init__(self, timeout: float) -> None:
            self.timeout = timeout

        def __enter__(self) -> _CatalogClient:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            del exc_type, exc, tb
            return False

        def get(self, url: str, headers: dict[str, str]) -> _CatalogResponse:
            assert "openrouter.ai/api/v1/models" in url
            assert headers["Authorization"].startswith("Bearer ")
            return _CatalogResponse()

    monkeypatch.setattr(provider_service.httpx, "Client", _CatalogClient)

    core = _Core(tmp_path)
    core.config.model_configs = {}
    core._current_model = {
        "provider": "openai",
        "model": "gpt-5",
        "client_preference": "native",
    }
    typed_core = cast(Any, core)

    saved = await opencode_auth_set(
        providerID="openrouter",
        auth={"type": "api", "key": "sk-or-v1-catalog-fixture"},
        core=typed_core,
    )
    assert saved is True
    assert provider_service._openrouter_catalog_models(
        api_key="sk-or-v1-catalog-fixture"
    )
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda *_args, **_kwargs: False,
    )

    providers_payload = await opencode_config_providers(core=typed_core)
    openrouter = next(
        item for item in providers_payload["providers"] if item["id"] == "openrouter"
    )
    assert openrouter["source"] == "api"
    assert "openai/gpt-5-mini" in openrouter["models"]
    assert (
        openrouter["models"]["openai/gpt-5-mini"]["capabilities"]["attachment"] is True
    )
    assert openrouter["models"]["openai/gpt-5-mini"]["cost"]["input"] == 0.00000125
    assert openrouter["models"]["openai/gpt-5-mini"]["cost"]["output"] == 0.00001
    assert set(openrouter["models"]["openai/gpt-5-mini"]["variants"].keys()) == {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }

    provider_payload = await opencode_provider_list(core=typed_core)
    openrouter_provider = next(
        item for item in provider_payload["all"] if item["id"] == "openrouter"
    )
    assert "openai/gpt-5-mini" in openrouter_provider["models"]
    assert openrouter_provider["models"]["openai/gpt-5-mini"]["reasoning"] is True
    assert openrouter_provider["models"]["openai/gpt-5-mini"][
        "release_date"
    ].startswith("2024-")
    assert set(
        openrouter_provider["models"]["openai/gpt-5-mini"]["variants"].keys()
    ) == {"none", "minimal", "low", "medium", "high", "xhigh"}


@pytest.mark.asyncio
async def test_models_dev_catalog_expands_openai_and_anthropic_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = cast(Any, getattr(provider_catalog, "_MODELS_DEV_CACHE"))
    cache["fetched_at"] = 0.0
    cache["providers"] = {}

    class _ModelsDevResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "openai": {
                    "id": "openai",
                    "models": {
                        "gpt-5.4": {
                            "id": "gpt-5.4",
                            "name": "GPT-5.4",
                            "attachment": True,
                            "reasoning": True,
                            "release_date": "2026-01-01T00:00:00+00:00",
                            "limit": {"context": 400000, "output": 128000},
                            "cost": {
                                "input": 1.25,
                                "output": 10.0,
                                "cache_read": 0.625,
                                "cache_write": 1.25,
                            },
                        }
                    },
                },
                "anthropic": {
                    "id": "anthropic",
                    "models": {
                        "claude-opus-4-6": {
                            "id": "claude-opus-4-6",
                            "name": "Claude Opus 4.6",
                            "attachment": True,
                            "reasoning": True,
                            "release_date": "2026-02-02T00:00:00+00:00",
                            "limit": {"context": 200000, "output": 64000},
                            "cost": {
                                "input": 3.0,
                                "output": 15.0,
                                "cache_read": 0.3,
                            },
                        }
                    },
                },
            }

    class _ModelsDevClient:
        def __init__(self, timeout: float) -> None:
            self.timeout = timeout

        def __enter__(self) -> _ModelsDevClient:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            del exc_type, exc, tb
            return False

        def get(self, url: str, headers: dict[str, str]) -> _ModelsDevResponse:
            assert "models.dev/api.json" in url
            assert "User-Agent" in headers
            return _ModelsDevResponse()

    monkeypatch.setattr(provider_catalog.httpx, "Client", _ModelsDevClient)
    assert provider_catalog.models_dev_provider_models({"openai", "anthropic"})
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda *_args, **_kwargs: False,
    )

    core = _Core(tmp_path)
    core.config.model_configs = {}
    core._current_model = {
        "provider": "openrouter",
        "model": "openai/gpt-5-codex",
        "client_preference": "openrouter",
    }
    typed_core = cast(Any, core)

    providers_payload = await opencode_config_providers(core=typed_core)
    provider_ids = {item["id"] for item in providers_payload["providers"]}
    assert "openai" in provider_ids
    assert "anthropic" in provider_ids

    openai = next(
        item for item in providers_payload["providers"] if item["id"] == "openai"
    )
    assert "gpt-5.4" in openai["models"]
    assert openai["models"]["gpt-5.4"]["capabilities"]["reasoning"] is True
    assert set(openai["models"]["gpt-5.4"]["variants"].keys()) == {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }

    anthropic = next(
        item for item in providers_payload["providers"] if item["id"] == "anthropic"
    )
    assert "claude-opus-4-6" in anthropic["models"]
    assert anthropic["models"]["claude-opus-4-6"]["cost"]["input"] == 3.0
    assert set(anthropic["models"]["claude-opus-4-6"]["variants"].keys()) == {
        "low",
        "medium",
        "high",
        "max",
    }

    provider_payload = await opencode_provider_list(core=typed_core)
    openai_provider = next(
        item for item in provider_payload["all"] if item["id"] == "openai"
    )
    assert "gpt-5.4" in openai_provider["models"]
    assert openai_provider["models"]["gpt-5.4"]["reasoning"] is True
    assert set(openai_provider["models"]["gpt-5.4"]["variants"].keys()) == {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }

    anthropic_provider = next(
        item for item in provider_payload["all"] if item["id"] == "anthropic"
    )
    assert "claude-opus-4-6" in anthropic_provider["models"]
    assert set(anthropic_provider["models"]["claude-opus-4-6"]["variants"].keys()) == {
        "low",
        "medium",
        "high",
        "max",
    }


@pytest.mark.asyncio
async def test_openai_oauth_catalog_replaces_static_openai_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = cast(Any, getattr(provider_catalog, "_OPENAI_CODEX_MODELS_CACHE"))
    cache["fetched_at"] = 0.0
    cache["cache_key"] = ""
    cache["models"] = {}

    class _CodexModelsResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "models": [
                    {
                        "slug": "gpt-5.6-sol",
                        "display_name": "GPT-5.6-Sol",
                        "visibility": "list",
                        "priority": 0,
                        "context_window": 400000,
                        "max_context_window": 1000000,
                        "input_modalities": ["text", "image"],
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                            {"effort": "max"},
                            {"effort": "ultra"},
                        ],
                        "supports_reasoning_summaries": True,
                    },
                    {
                        "slug": "gpt-5.6-luna",
                        "display_name": "GPT-5.6-Luna",
                        "visibility": "list",
                        "priority": 3,
                        "context_window": 400000,
                        "max_context_window": 1000000,
                        "input_modalities": ["text", "image"],
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "max"},
                        ],
                    },
                    {
                        "slug": "gpt-5.5",
                        "display_name": "GPT-5.5",
                        "visibility": "list",
                        "priority": 1,
                        "context_window": 272000,
                        "max_context_window": 1000000,
                        "input_modalities": ["text", "image"],
                        "supported_reasoning_levels": [{"effort": "xhigh"}],
                    },
                    {
                        "slug": "gpt-5.3-codex",
                        "display_name": "gpt-5.3-codex",
                        "visibility": "list",
                        "priority": 6,
                        "context_window": 272000,
                        "max_context_window": 272000,
                        "input_modalities": ["text", "image"],
                        "supported_reasoning_levels": [{"effort": "medium"}],
                    },
                    {
                        "slug": "gpt-5.4",
                        "display_name": "gpt-5.4",
                        "visibility": "list",
                        "priority": 2,
                        "context_window": 272000,
                        "max_context_window": 1000000,
                        "input_modalities": ["text", "image"],
                        "supported_reasoning_levels": [{"effort": "xhigh"}],
                    },
                    {
                        "slug": "codex-auto-review",
                        "display_name": "Codex Auto Review",
                        "visibility": "hide",
                        "priority": 29,
                    },
                ]
            }

    class _CodexModelsClient:
        def __init__(self, timeout: float) -> None:
            self.timeout = timeout

        def __enter__(self) -> _CodexModelsClient:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            del exc_type, exc, tb
            return False

        def get(
            self,
            url: str,
            headers: dict[str, str],
            params: dict[str, str],
        ) -> _CodexModelsResponse:
            assert url.endswith("/backend-api/codex/models")
            assert headers["Authorization"] == "Bearer access-token"
            assert headers["ChatGPT-Account-ID"] == "acct_123"
            assert params["client_version"] == "1.0.0"
            return _CodexModelsResponse()

    monkeypatch.setattr(provider_catalog.httpx, "Client", _CodexModelsClient)
    oauth_record = {
        "type": "oauth",
        "access": "access-token",
        "refresh": "refresh-token",
        "expires": int(time.time() * 1000) + 3600000,
        "accountId": "acct_123",
    }
    assert provider_catalog.codex_oauth_provider_models(oauth_record)
    monkeypatch.setattr(
        provider_service,
        "_schedule_provider_catalog_refresh",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        provider_service,
        "get_provider_credentials",
        lambda: {"openai": oauth_record},
    )

    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    providers_payload = await opencode_config_providers(core=typed_core)
    openai = next(
        item for item in providers_payload["providers"] if item["id"] == "openai"
    )

    assert list(openai["models"].keys()) == [
        "gpt-5.6-sol",
        "gpt-5.5",
        "gpt-5.4",
        "gpt-5.6-luna",
        "gpt-5.3-codex",
    ]
    assert "gpt-5" not in openai["models"]
    assert "codex-auto-review" not in openai["models"]
    assert providers_payload["default"]["openai"] == "gpt-5.6-sol"
    assert openai["models"]["gpt-5.6-sol"]["capabilities"]["attachment"] is True
    assert openai["models"]["gpt-5.6-sol"]["capabilities"]["reasoning"] is True
    assert set(openai["models"]["gpt-5.6-sol"]["variants"].keys()) == {
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    }
    assert set(openai["models"]["gpt-5.6-luna"]["variants"].keys()) == {
        "low",
        "medium",
        "high",
        "max",
    }
    assert set(openai["models"]["gpt-5.5"]["variants"].keys()) == {"xhigh"}

    provider_payload = await opencode_provider_list(core=typed_core)
    openai_provider = next(
        item for item in provider_payload["all"] if item["id"] == "openai"
    )
    assert list(openai_provider["models"].keys()) == [
        "gpt-5.6-sol",
        "gpt-5.5",
        "gpt-5.4",
        "gpt-5.6-luna",
        "gpt-5.3-codex",
    ]
    assert provider_payload["default"]["openai"] == "gpt-5.6-sol"


@pytest.mark.asyncio
async def test_provider_filters_hide_disabled_models_dev_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = cast(Any, getattr(provider_catalog, "_MODELS_DEV_CACHE"))
    cache["fetched_at"] = time.time()
    cache["providers"] = {
        "openai": {
            "id": "openai",
            "models": {"gpt-5": {"id": "gpt-5", "name": "GPT-5", "limit": {}}},
        },
        "anthropic": {
            "id": "anthropic",
            "models": {
                "claude-4.5-sonnet": {
                    "id": "claude-4.5-sonnet",
                    "name": "Claude 4.5 Sonnet",
                    "limit": {},
                }
            },
        },
    }

    monkeypatch.setattr(
        provider_service,
        "load_config",
        lambda: {
            "enabled_providers": ["openai", "anthropic"],
            "disabled_providers": ["anthropic"],
        },
    )

    core = _Core(tmp_path)
    core.config.model_configs = {}
    typed_core = cast(Any, core)

    providers_payload = await opencode_config_providers(core=typed_core)
    provider_ids = {item["id"] for item in providers_payload["providers"]}
    assert "openai" in provider_ids
    assert "anthropic" not in provider_ids

    provider_payload = await opencode_provider_list(core=typed_core)
    list_ids = {item["id"] for item in provider_payload["all"]}
    assert "openai" in list_ids
    assert "anthropic" not in list_ids


@pytest.mark.asyncio
async def test_native_openai_config_exposes_reasoning_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = _Core(tmp_path)
    core.config.model_configs = {
        "openai/gpt-5.4": {
            "provider": "openai",
            "model": "gpt-5.4",
            "max_output_tokens": 8192,
            "context_window": 128000,
        }
    }
    core.model_config.provider = "openai"
    core.model_config.client_preference = "native"
    core._current_model = {
        "provider": "openai",
        "model": "gpt-5.4",
        "client_preference": "native",
        "max_output_tokens": 8192,
        "context_window": 128000,
    }
    typed_core = cast(Any, core)

    monkeypatch.setattr(provider_service, "models_dev_provider_models", lambda *_: {})

    providers_payload = await opencode_config_providers(core=typed_core)
    openai = next(
        item for item in providers_payload["providers"] if item["id"] == "openai"
    )
    assert openai["models"]["gpt-5.4"]["capabilities"]["reasoning"] is True
    assert set(openai["models"]["gpt-5.4"]["variants"].keys()) == {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }

    provider_payload = await opencode_provider_list(core=typed_core)
    openai_provider = next(
        item for item in provider_payload["all"] if item["id"] == "openai"
    )
    assert openai_provider["models"]["gpt-5.4"]["reasoning"] is True
    assert set(openai_provider["models"]["gpt-5.4"]["variants"].keys()) == {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }


@pytest.mark.asyncio
async def test_auth_set_and_remove_round_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / "provider_auth.json"
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(store_path))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    core = _Core(tmp_path)
    typed_core = cast(Any, core)
    try:
        saved = await opencode_auth_set(
            providerID="openrouter",
            auth={"type": "api", "key": "sk-or-v1-fixture"},
            core=typed_core,
        )
        assert saved is True
        assert os.environ.get("OPENROUTER_API_KEY") == "sk-or-v1-fixture"
        assert core.refresh_api_client_calls == 1

        providers = await opencode_provider_list(core=typed_core)
        assert "openrouter" in providers["connected"]

        records = get_provider_auth_records()
        assert records["openrouter"]["key"] == "sk-or-v1-fixture"

        removed = await opencode_auth_remove(providerID="openrouter")
        assert removed is True
        assert "openrouter" not in get_provider_auth_records()
    finally:
        os.environ.pop("OPENROUTER_API_KEY", None)


@pytest.mark.asyncio
async def test_auth_set_bad_payload_returns_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / "provider_auth_invalid.json"
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(store_path))

    core = _Core(tmp_path)
    typed_core = cast(Any, core)
    with pytest.raises(HTTPException) as exc:
        await opencode_auth_set(
            providerID="openrouter",
            auth={"type": "api"},
            core=typed_core,
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_oauth_routes_delegate_to_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _authorize(provider_id: str, method: int) -> dict[str, str]:
        seen["authorize"] = (provider_id, method)
        return {
            "url": "https://example.com/device",
            "method": "auto",
            "instructions": "Enter code: ABCD",
        }

    async def _callback(provider_id: str, method: int, code: str | None = None) -> bool:
        seen["callback"] = (provider_id, method, code)
        return True

    monkeypatch.setattr(routes_module, "provider_oauth_authorize", _authorize)
    monkeypatch.setattr(routes_module, "provider_oauth_callback", _callback)

    authorized = await opencode_provider_oauth_authorize(
        providerID="openai",
        request=ProviderOAuthAuthorizeRequest(method=1),
    )
    assert authorized["method"] == "auto"
    assert seen["authorize"] == ("openai", 1)

    completed = await opencode_provider_oauth_callback(
        providerID="openai",
        request=ProviderOAuthCallbackRequest(method=1, code="token-code"),
    )
    assert completed is True
    assert seen["callback"] == ("openai", 1, "token-code")


@pytest.mark.asyncio
async def test_oauth_callback_applies_runtime_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = _Core(tmp_path)
    typed_core = cast(Any, core)
    seen: dict[str, Any] = {}

    async def _callback(provider_id: str, method: int, code: str | None = None) -> bool:
        seen["callback"] = (provider_id, method, code)
        return True

    def _records() -> dict[str, dict[str, Any]]:
        return {
            "openai": {
                "type": "oauth",
                "access": "oauth-access",
                "refresh": "oauth-refresh",
                "expires": 9_999_999_999_000,
                "accountId": "acct_test_runtime",
            }
        }

    def _apply(core_obj: Any, provider_id: str, auth_record: dict[str, Any]) -> None:
        seen["runtime"] = (core_obj, provider_id, auth_record)

    monkeypatch.setattr(routes_module, "provider_oauth_callback", _callback)
    monkeypatch.setattr(routes_module, "get_provider_auth_records", _records)
    monkeypatch.setattr(routes_module, "apply_auth_to_runtime", _apply)

    completed = await opencode_provider_oauth_callback(
        providerID="openai",
        request=ProviderOAuthCallbackRequest(method=0, code="browser-code"),
        core=typed_core,
    )
    assert completed is True
    assert seen["callback"] == ("openai", 0, "browser-code")
    runtime_core, runtime_provider, runtime_record = seen["runtime"]
    assert runtime_core is typed_core
    assert runtime_provider == "openai"
    assert runtime_record["accountId"] == "acct_test_runtime"


@pytest.mark.asyncio
async def test_oauth_callback_refreshes_active_openai_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = _Core(tmp_path)
    core.model_config.provider = "openai"
    core.model_config.client_preference = "native"
    core._current_model = {
        "provider": "openai",
        "model": "gpt-5.4",
        "client_preference": "native",
    }
    typed_core = cast(Any, core)

    async def _callback(provider_id: str, method: int, code: str | None = None) -> bool:
        assert (provider_id, method, code) == ("openai", 0, "browser-code")
        return True

    def _records() -> dict[str, dict[str, Any]]:
        return {
            "openai": {
                "type": "oauth",
                "access": "oauth-access",
                "refresh": "oauth-refresh",
                "expires": 9_999_999_999_000,
                "accountId": "acct_test_runtime",
            }
        }

    monkeypatch.setattr(routes_module, "provider_oauth_callback", _callback)
    monkeypatch.setattr(routes_module, "get_provider_auth_records", _records)

    completed = await opencode_provider_oauth_callback(
        providerID="openai",
        request=ProviderOAuthCallbackRequest(method=0, code="browser-code"),
        core=typed_core,
    )

    assert completed is True
    assert core.refresh_api_client_calls == 1


@pytest.mark.asyncio
async def test_api_v1_aliases_match_opencode_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / "provider_auth_aliases.json"
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(store_path))

    core = _Core(tmp_path)
    typed_core = cast(Any, core)

    config = await api_config_get(core=typed_core)
    assert config["default_agent"] == "default"

    updated = await api_config_update(
        config={"model": "openai/gpt-5", "default_agent": "builder"},
        core=typed_core,
    )
    assert updated["default_agent"] == "builder"

    providers = await api_config_providers(core=typed_core)
    assert isinstance(providers["providers"], list)

    provider_list = await api_provider_list(core=typed_core)
    assert "all" in provider_list

    methods = await api_provider_auth(core=typed_core)
    assert "openai" in methods

    saved = await api_auth_set(
        providerID="openrouter",
        auth={"type": "api", "key": "sk-alias"},
        core=typed_core,
    )
    assert saved is True

    removed = await api_auth_remove(providerID="openrouter")
    assert removed is True

    disposed = await opencode_instance_dispose()
    assert disposed is True

    disposed_alias = await api_instance_dispose()
    assert disposed_alias is True

    seen: dict[str, Any] = {}

    async def _authorize(provider_id: str, method: int) -> dict[str, str]:
        seen["authorize"] = f"{provider_id}:{method}"
        return {
            "url": "https://example.com/device",
            "method": "auto",
            "instructions": "Enter code: ABCD",
        }

    async def _callback(provider_id: str, method: int, code: str | None = None) -> bool:
        seen["callback"] = f"{provider_id}:{method}:{code}"
        return True

    monkeypatch.setattr(routes_module, "provider_oauth_authorize", _authorize)
    monkeypatch.setattr(routes_module, "provider_oauth_callback", _callback)

    auth_data = await api_provider_oauth_authorize(
        providerID="openai",
        request=ProviderOAuthAuthorizeRequest(method=0),
    )
    assert auth_data["method"] == "auto"
    assert seen["authorize"] == "openai:0"

    callback_ok = await api_provider_oauth_callback(
        providerID="openai",
        request=ProviderOAuthCallbackRequest(method=0, code="alias-code"),
    )
    assert callback_ok is True
    assert seen["callback"] == "openai:0:alias-code"


def test_http_route_wiring_for_config_provider_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / "provider_auth_http.json"
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(store_path))

    async def _authorize(provider_id: str, method: int) -> dict[str, str]:
        del provider_id, method
        return {
            "url": "https://example.com/device",
            "method": "auto",
            "instructions": "Enter code: TEST",
        }

    async def _callback(provider_id: str, method: int, code: str | None = None) -> bool:
        del provider_id, method, code
        return True

    monkeypatch.setattr(routes_module, "provider_oauth_authorize", _authorize)
    monkeypatch.setattr(routes_module, "provider_oauth_callback", _callback)

    core = _Core(tmp_path)
    cast(Any, routes_module.router).core = cast(Any, core)
    app = FastAPI()
    app.include_router(routes_module.router)

    with TestClient(app) as client:
        config_response = client.get("/config")
        assert config_response.status_code == 200

        config_alias_response = client.get("/api/v1/config")
        assert config_alias_response.status_code == 200

        provider_response = client.get("/provider")
        assert provider_response.status_code == 200

        provider_alias_response = client.get("/api/v1/provider")
        assert provider_alias_response.status_code == 200

        auth_methods_response = client.get("/provider/auth")
        assert auth_methods_response.status_code == 200

        auth_set_response = client.put(
            "/auth/openrouter",
            json={"type": "api", "key": "sk-http"},
        )
        assert auth_set_response.status_code == 200
        assert auth_set_response.json() is True

        auth_remove_response = client.delete("/api/v1/auth/openrouter")
        assert auth_remove_response.status_code == 200
        assert auth_remove_response.json() is True

        dispose_response = client.post("/instance/dispose")
        assert dispose_response.status_code == 200
        assert dispose_response.json() is True

        dispose_alias_response = client.post("/api/v1/instance/dispose")
        assert dispose_alias_response.status_code == 200
        assert dispose_alias_response.json() is True

        oauth_authorize_response = client.post(
            "/provider/openai/oauth/authorize",
            json={"method": 0},
        )
        assert oauth_authorize_response.status_code == 200

        oauth_authorize_missing_method = client.post(
            "/provider/openai/oauth/authorize",
            json={},
        )
        assert oauth_authorize_missing_method.status_code == 422

        oauth_callback_response = client.post(
            "/api/v1/provider/openai/oauth/callback",
            json={"method": 0},
        )
        assert oauth_callback_response.status_code == 200
        assert oauth_callback_response.json() is True

        oauth_callback_missing_method = client.post(
            "/api/v1/provider/openai/oauth/callback",
            json={},
        )
        assert oauth_callback_missing_method.status_code == 422


@pytest.mark.asyncio
async def test_modal_auth_method_and_catalog_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_path = tmp_path / "provider_auth_modal.json"
    monkeypatch.setenv("PENGUIN_PROVIDER_AUTH_STORE", str(store_path))
    monkeypatch.setenv("MODAL_ENDPOINT", "https://example-endpoint.modal.direct")
    monkeypatch.setenv("MODAL_PROXY_TOKEN_ID", "wk-test")
    monkeypatch.setenv("MODAL_PROXY_TOKEN_SECRET", "ws-test")

    core = _Core(tmp_path)
    methods = await opencode_provider_auth(core=cast(Any, core))
    assert methods["modal"] == [
        {"type": "modal", "label": "Connect an existing Auto Endpoint"}
    ]

    providers = await opencode_provider_list(core=cast(Any, core))
    modal = next(
        (provider for provider in providers["all"] if provider["id"] == "modal"),
        None,
    )
    assert modal is not None
    assert "modal" in providers["connected"]
    assert "moonshotai/Kimi-K3" in modal["models"]
    kimi = modal["models"]["moonshotai/Kimi-K3"]
    assert kimi["name"] == "Kimi K3"
    assert kimi["limit"]["context"] == 1_000_000
    assert kimi["attachment"] is True
    assert kimi["tool_call"] is True
    assert kimi["reasoning"] is True
    assert kimi["variants"] == {
        "low": {"reasoning": {"effort": "low"}},
        "high": {"reasoning": {"effort": "high"}},
        "max": {"reasoning": {"effort": "max"}},
    }


@pytest.mark.asyncio
async def test_concurrent_assignment_policy_contexts_are_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    entered = 0
    both_entered = asyncio.Event()
    observed = []

    class PolicyCore(_Core):
        async def process(self, **kwargs: Any) -> dict[str, Any]:
            nonlocal entered
            before = get_current_execution_context()
            entered += 1
            if entered == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), 2)
            after = get_current_execution_context()
            assert after is before
            assert after is not None and after.approval_policy is not None
            observed.append(after.approval_policy["shell"])
            return {"assistant_response": "done", "action_results": []}

    core = PolicyCore(tmp_path)
    await asyncio.gather(
        *[
            handle_chat_message(
                request=MessageRequest(
                    text=f"assignment {decision}",
                    session_id=f"policy-{decision}",
                    require_existing_session=False,
                    approval_policy={"shell": decision},
                ),
                core=core,
                http_request=_api_request(api_key="link-service-secret"),
            )
            for decision in ("allow", "deny")
        ]
    )
    assert sorted(observed) == ["allow", "deny"]
    assert get_current_execution_context() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("yolo", ["1", "true", "yes"])
async def test_policy_only_assignment_rejected_when_enforcement_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yolo: str
) -> None:
    monkeypatch.setenv("LINK_API_KEY", "link-service-secret")
    monkeypatch.setenv("PENGUIN_YOLO", yolo)
    with pytest.raises(HTTPException) as raised:
        await handle_chat_message(
            request=MessageRequest(
                text="assignment", approval_policy={"shell": "deny"}
            ),
            core=_Core(tmp_path),
            http_request=_api_request(api_key="link-service-secret"),
        )
    assert raised.value.status_code == 503
