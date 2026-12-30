"""Local model discovery and route contracts. No listeners or real credentials."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from penguin.llm.local_endpoint import (
    LocalEndpointError,
    local_endpoint,
    normalize_endpoint,
    save_endpoint,
    select_local_model,
)
from penguin.llm.local_setup import main as configure
from penguin.web import routes
from penguin.web.services import (
    local_discovery as discovery,
    opencode_provider as providers,
    session_view,
)
from penguin.web.services.provider_credentials import (
    get_provider_credential,
    provider_connected,
    remove_provider_credential,
    set_provider_credential,
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery, "_CACHE", {})
    monkeypatch.setattr(discovery, "_GENERATION", {})
    monkeypatch.setattr(providers, "load_config", lambda: {})
    monkeypatch.setenv("PENGUIN_PROVIDER_CATALOG_BACKGROUND", "0")
    for name in ("OLLAMA_HOST", "OLLAMA_API_KEY", "PENGUIN_LOCAL_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "value",
    [
        "ftp://host",
        "http://host:0",
        "http://host:99999",
        "https://token@example.org",
        "http://localhost#token",
        "https://host?key=private",
        "http://localhost/../api",
        "http://localhost\\@evil",
        "http://127.0.0.1/%2fsecret",
        "http://127.0.0.1:/",
        "https://ollama.com",
        "http://bad host",
        "http://localhost\t.example.org",
    ],
)
def test_invalid_target_is_never_reflected(value: str) -> None:
    with pytest.raises(LocalEndpointError) as failure:
        normalize_endpoint("ollama", value)
    assert value not in str(failure.value)


def test_endpoint_precedence_and_explicit_remote_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = local_endpoint("ollama")
    assert target.url == "http://localhost:11434"
    assert target.headers == {}
    assert target.mode == "local"
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11300/")
    assert local_endpoint("ollama").url == "http://127.0.0.1:11300"
    remote = "http://192.168.1.5:11434"
    monkeypatch.setenv("OLLAMA_HOST", remote)
    assert local_endpoint("ollama").mode == "remote"
    assert not local_endpoint("ollama").trusted
    with pytest.raises(LocalEndpointError, match="Remote"):
        save_endpoint("ollama", remote)
    with pytest.raises(LocalEndpointError, match="Plain HTTP"):
        save_endpoint("ollama", remote, trust_remote=True)
    target = save_endpoint("ollama", remote, trust_remote=True, trust_plaintext=True)
    assert len(target.warnings) == 2
    with pytest.raises(ValueError, match="HTTPS"):
        set_provider_credential(
            "ollama", {"type": "api", "endpoint": remote, "key": "test-token"}
        )
    target = save_endpoint("ollama", "http://[::1]:11434///")
    assert target.url == "http://[::1]:11434"
    assert target.mode == "local"
    assert target.source == "config"
    assert not target.warnings
    assert get_provider_credential("ollama") is None


def test_cli_token_is_bound_to_the_saved_endpoint_and_removable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("getpass.getpass", lambda _: "dedicated-test-token")
    url = "https://llm.example.org/internal"
    assert configure(["ollama", "--endpoint", url, "--trust-remote", "--token"]) == 0
    target = local_endpoint("ollama")
    assert target.headers == {"Authorization": "Bearer dedicated-test-token"}
    settings = Path.home() / ".config/penguin/providers/local.json"
    assert "dedicated-test-token" not in settings.read_text(encoding="utf-8")
    assert "dedicated-test-token" not in repr(target)
    assert "dedicated-test-token" not in capsys.readouterr().out
    assert configure(["ollama", "--remove-token"]) == 0
    assert get_provider_credential("ollama") is None
    assert local_endpoint("ollama").url == url
    assert local_endpoint("ollama").headers == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ("timeout", "timeout"),
        ("refused", "unreachable"),
        ("invalid", "incompatible"),
        ("wrong", "incompatible"),
        ("redirect", "incompatible"),
        ("oversized", "incompatible"),
        ("auth", "unauthorized"),
        ("bad-tags", "incompatible"),
        ("bad-model", "incompatible"),
        ("empty", "empty"),
        ("healthy", "ready"),
    ],
)
async def test_native_probe_distinguishes_failure_empty_and_ready(
    response: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
    monkeypatch.setenv("OLLAMA_API_KEY", "ambient-cloud-key")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid")
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.method == "GET"
        assert request.url.host == "localhost"
        assert not request.content
        assert not request.url.query
        assert "authorization" not in request.headers
        if request.url.path == "/api/version":
            if response == "timeout":
                raise httpx.ReadTimeout("sensitive")
            if response == "refused":
                raise httpx.ConnectError("sensitive")
            if response == "invalid":
                return httpx.Response(200, content=b"{sensitive")
            if response == "wrong":
                return httpx.Response(200, json={"version": "hello"})
            if response == "redirect":
                return httpx.Response(
                    302, headers={"location": "https://sensitive.invalid"}
                )
            if response == "oversized":
                return httpx.Response(200, content=b"x" * (discovery._MAX_BYTES + 1))
            return httpx.Response(200, json={"version": "0.6.4"})
        assert request.url.path == "/api/tags"
        if response == "auth":
            return httpx.Response(401, text="sensitive")
        if response == "bad-tags":
            return httpx.Response(200, json={"models": "sensitive"})
        if response == "bad-model":
            return httpx.Response(200, json={"models": [{}]})
        models = [] if response == "empty" else [{"name": "acme/custom:Q4"}]
        return httpx.Response(200, json={"models": models})

    assert not provider_connected("ollama")
    transport = httpx.MockTransport(handler)
    result = await discovery.discover_local("ollama", transport=transport)
    assert result.state == expected
    assert "sensitive" not in json.dumps(result.payload())
    assert result.connected == (expected in {"empty", "ready"})
    assert provider_connected("ollama") == result.connected
    assert result.ready == (expected == "ready")
    if response == "auth":
        assert result.detected and not result.authorized
    assert not result.payload()["selected"]
    assert get_provider_credential("ollama") is None
    before = list(calls)
    assert await discovery.discover_local("ollama", transport=transport) == result
    assert calls == before
    await discovery.discover_local("ollama", transport=transport, refresh=True)
    assert calls == before + before


@pytest.mark.asyncio
async def test_cancelled_or_superseded_probe_cannot_publish_stale_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed(_: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"data": [{"id": "old-model"}]})

    transport = httpx.MockTransport(delayed)
    first = asyncio.create_task(discovery.discover_local("local", transport=transport))
    await asyncio.wait_for(entered.wait(), 1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert discovery.cached_discovery("local").state == "unprobed"

    monkeypatch.setattr(discovery, "_PROBE_DEADLINE", 0.01)
    timeout = await discovery.discover_local("local", transport=transport)
    assert timeout.state == "timeout"
    monkeypatch.setattr(discovery, "_PROBE_DEADLINE", 3)
    entered.clear()
    old = asyncio.create_task(
        discovery.discover_local("local", refresh=True, transport=transport)
    )
    await asyncio.wait_for(entered.wait(), 1)
    fresh = await discovery.discover_local(
        "local",
        refresh=True,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": [{"id": "current"}]})
        ),
    )
    release.set()
    assert (await old).models == fresh.models
    assert list(discovery.cached_discovery("local").models) == ["current"]
    monkeypatch.setattr(discovery, "time", SimpleNamespace(monotonic=lambda: 1e18))
    assert discovery.cached_discovery("local").state == "unprobed"


@pytest.mark.asyncio
async def test_credential_rotation_endpoint_switch_and_no_ambient_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai")
    monkeypatch.setenv("LOCAL_API_KEY", "ambient-local")
    url = "https://models.example.org/base/v1"
    monkeypatch.setenv("PENGUIN_LOCAL_ENDPOINT", url)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == f"{url}/models"
        calls.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"id": "vendor/model:42"}]})

    transport = httpx.MockTransport(handler)
    untrusted = await discovery.discover_local("local", transport=transport)
    assert untrusted.state == "unconfirmed"
    assert not calls
    save_endpoint("local", url, trust_remote=True)
    for key in ("first-key", "second-key"):
        set_provider_credential("local", {"type": "api", "key": key, "endpoint": url})
        assert discovery.cached_discovery("local").state == "unprobed"
        result = await discovery.discover_local("local", transport=transport)
        assert result.ready
        assert key not in repr(result)
        assert key not in json.dumps(result.payload())
    assert calls == ["Bearer first-key", "Bearer second-key"]
    echoed = await discovery.discover_local(
        "local",
        refresh=True,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": [{"id": "second-key"}]})
        ),
    )
    assert echoed.state == "incompatible"
    assert "second-key" not in repr(echoed)
    await discovery.discover_local("local", refresh=True, transport=transport)
    old = local_endpoint("local")
    select_local_model(old, "vendor/model:42")
    assert discovery.cached_discovery("local").payload()["selected"]
    new = save_endpoint("local", "http://localhost:1234")
    assert new.url == "http://localhost:1234/v1"
    assert new.headers == {}
    assert new.selected_model is None
    assert discovery.cached_discovery("local").state == "unprobed"
    with pytest.raises(LocalEndpointError, match="changed"):
        select_local_model(old, "vendor/model:42")
    assert remove_provider_credential("local")
    assert local_endpoint("local").url == new.url


@pytest.mark.asyncio
async def test_ollama_cloud_is_explicit_and_requires_its_own_key() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer cloud-test-token"
        return httpx.Response(200, json={"models": [{"name": "cloud-model"}]})

    transport = httpx.MockTransport(handler)
    assert (
        await discovery.discover_local("ollama_cloud", transport=transport)
    ).state == "unconfirmed"
    endpoint = save_endpoint("ollama_cloud", "https://ollama.com", trust_remote=True)
    assert (
        await discovery.discover_local("ollama_cloud", transport=transport)
    ).state == "unauthorized"
    assert not calls
    set_provider_credential(
        "ollama_cloud",
        {"type": "api", "key": "cloud-test-token", "endpoint": endpoint.url},
    )
    cloud = await discovery.discover_local("ollama_cloud", transport=transport)
    assert cloud.ready
    assert calls == ["https://ollama.com/api/tags"]
    assert local_endpoint("ollama").headers == {}


@pytest.mark.asyncio
async def test_picker_routes_refresh_and_selection_preserve_exact_model_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "ollama/tagged-vision-reasoning:Q4"
    available = True
    calls = []

    async def serve(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.url.host == "localhost"
        if not available:
            raise httpx.ConnectError("offline")
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "1.2.3"})
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "name": model,
                        "size": 123,
                        "modified_at": "2026-06-01",
                        "details": {
                            "family": "tagged",
                            "parameter_size": "1B",
                            "quantization_level": "Q4",
                        },
                    },
                    {"name": "ns/model:latest", "context_length": 8192},
                    {"name": "hosted:cloud"},
                    {"name": "other:9b-cloud"},
                    {"name": "proxied", "remote_host": "https://example.org"},
                ]
            },
        )

    async def discover(
        provider: str, *, refresh: bool = False
    ) -> discovery.LocalDiscovery:
        return await discovery.discover_local(
            provider, refresh=refresh, transport=httpx.MockTransport(serve)
        )

    monkeypatch.setattr(providers, "discover_local", discover)
    current = {"provider": "ollama", "model": "retired"}
    loaded = []

    async def load_model(selector: str) -> bool:
        loaded.append(selector)
        current["model"] = selector.partition("/")[2]
        return True

    core = SimpleNamespace(
        config=SimpleNamespace(model_configs={model: {"provider": "openrouter"}}),
        get_current_model=lambda: current,
        load_model=load_model,
    )
    monkeypatch.setattr(
        providers,
        "_schedule_provider_catalog_refresh",
        lambda _: pytest.fail("cloud refresh"),
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_core] = lambda: core
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        methods = (await api.get("/provider/auth")).json()
        assert [method["type"] for method in methods["ollama"]] == ["local", "remote"]
        assert methods["ollama_cloud"][0]["type"] == "api"
        assert "ollama" not in (await api.get("/provider")).json()["connected"]
        assert not calls
        data = (
            await api.get("/provider/ollama/local?endpoint=https://untrusted.invalid")
        ).json()
        assert data["local"]["ready"] and not data["local"]["selected"]
        assert list(data["models"]) == ["ns/model:latest", model]
        assert (await api.get("/provider/ollama/local")).json() == data
        assert calls == ["/api/version", "/api/tags"]
        payload = (await api.get("/provider")).json()
        assert "ollama" in payload["connected"]
        item = next(item for item in payload["all"] if item["id"] == "ollama")
        assert item == data
        assert item["models"][model]["options"]["local"] == {
            "family": "tagged",
            "parameter_size": "1B",
            "quantization_level": "Q4",
            "size": 123,
            "modified_at": "2026-06-01",
        }
        assert not item["models"][model]["tool_call"]
        config = (await api.get("/config/providers")).json()
        mapped = next(item for item in config["providers"] if item["id"] == "ollama")[
            "models"
        ]
        assert mapped[model]["limit"] == {"context": 0, "output": 0}
        assert mapped["ns/model:latest"]["limit"]["context"] == 8192
        assert not any(
            mapped[model]["capabilities"][key]
            for key in ("reasoning", "attachment", "toolcall")
        )
        assert "variants" not in mapped[model]
        response = await api.patch("/config", json={"model": f"ollama/{model}"})
        assert (
            response.status_code == 200
            and response.json()["model"] == f"ollama/{model}"
        )
        assert loaded == [f"ollama/{model}"]
        assert local_endpoint("ollama").selected_model == model
        session = SimpleNamespace(metadata={"providerID": "ollama", "modelID": model})
        restored = session_view._resolve_session_model_state(core, session)
        assert restored["modelID"] == model
        assert (await api.get("/provider")).json()["default"]["ollama"] == model
        assert get_provider_credential("ollama") is None
        available = False
        failed = (
            await api.post(
                "/provider/ollama/local/refresh", json={"endpoint": "http://other"}
            )
        ).json()
        assert failed["local"]["state"] == "unreachable"
        assert failed["models"] == {}
        assert local_endpoint("ollama").selected_model == model
        assert "ollama" not in (await api.get("/provider")).json()["connected"]
        monkeypatch.setattr(
            providers, "load_config", lambda: {"disabled_providers": ["ollama"]}
        )
        assert (await api.get("/provider/ollama/local")).status_code == 404
        assert (await api.get("/provider/openai/local")).status_code == 404
