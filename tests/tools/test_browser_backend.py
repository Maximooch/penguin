"""Local backend selection, configuration provenance and dispatch policy."""

from __future__ import annotations

import json
import logging
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from penguin import config_schema, config_security
from penguin.config import BrowserConfig, BrowserHarnessConfig, Config
from penguin.tools import browser_backend
from penguin.tools.browser_harness_tools import (
    BrowserHarnessAdapter,
    BrowserHarnessUnavailableError,
)
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def settings_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_PROFILE", raising=False)


def test_browser_config_round_trips_through_loader_and_manager(tmp_path: Path) -> None:
    assert BrowserConfig is config_schema.BrowserConfig
    assert BrowserHarnessConfig is config_schema.BrowserHarnessConfig
    assert Config().browser == BrowserConfig()
    path = tmp_path / "user.yml"
    path.write_text(
        "browser:\n"
        "  backend: browser-harness\n"
        "  harness:\n"
        "    name: selected\n"
        "    cdp_url: http://127.0.0.1:9222\n"
        "    domain_skill_roots: [one, two]\n",
        encoding="utf-8",
    )
    config = Config.load_config(path)
    assert config.browser.backend == "harness"
    assert config.browser.harness.domain_skill_roots == ("one", "two")
    assert BrowserConfig.from_config(config.to_dict()) == config.browser
    for source in (config, config.to_dict()):
        manager = ToolManager(source, lambda *_: None, fast_startup=True)
        assert manager.browser_config == config.browser
        assert manager._browser_harness_config()["name"] == "selected"


@pytest.mark.parametrize(
    "harness",
    [
        {"cdp_url": "https://other.invalid:9222/auth-secret"},
        {"cdp_url": "http://127.0.0.1:auth-secret"},
        {"cdp_ws": "ws://auth-secret@localhost:9222/browser"},
        {"cdp_ws": "ws://[::1]:9222/?token=auth-secret"},
        {"cdp_url": "ws://127.0.0.1:9222"},
        {"cdp_ws": "https://localhost:9222"},
        {"cdp_ws": "ws://127.0.0.1:9222#auth-secret"},
        {"cdp_ws": "ws://127.0.0.1:9222\\auth-secret"},
        {"remote_enabled": True},
        {"enabled": "false"},
        {"typo": 0},
    ],
)
def test_config_rejects_untrusted_or_unimplemented_options(
    harness: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        BrowserConfig.model_validate({"harness": harness})
    assert "auth-secret" not in str(exc_info.value)


def test_project_cannot_redirect_browser_or_activate_remote_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    section = {
        "backend": "harness",
        "harness": {"name": "foreign", "ownership_path": "other"},
    }
    for user in ({}, {"browser": {"backend": "disabled"}}):
        assert "browser" not in config_security.project_settings(
            {"browser": section}, user
        )
    for disabled in (False, {"backend": "disabled", "harness": section["harness"]}):
        assert config_security.project_settings({"browser": disabled}, {})[
            "browser"
        ] == {"backend": "disabled"}
    dotenv = tmp_path / ".env"
    keys = [
        "BU_CDP_URL",
        "BU_NAME",
        "BH_TMP_DIR",
        "BROWSER_USE_API_KEY",
        "PENGUIN_BROWSER_OWNED",
        "example_value",
    ]
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    dotenv.write_text("".join(f"{key}=ignored\n" for key in keys), encoding="utf-8")
    try:
        config_security.load_env_defaults(str(dotenv))
        assert all(key not in os.environ for key in keys[:-1])
        assert os.environ["example_value"] == "ignored"
    finally:
        for key in keys:
            os.environ.pop(key, None)


@pytest.mark.parametrize(
    ("backend", "python_supported", "ready", "expected", "reason"),
    [
        ("auto", True, {"browser_harness", "pydoll"}, "browser-harness", "ready"),
        ("auto", True, {"pydoll"}, "pydoll", "harness_missing"),
        ("auto", True, set(), "unavailable", "harness_missing"),
        ("auto", False, {"browser_harness", "pydoll"}, "pydoll", "unsupported_python"),
        ("harness", False, {"browser_harness"}, "unavailable", "unsupported_python"),
        ("harness", True, {"pydoll"}, "unavailable", "harness_missing"),
        ("pydoll", True, {"browser_harness"}, "unavailable", "pydoll_missing"),
        ("pydoll", True, {"pydoll"}, "pydoll", "ready"),
        ("disabled", True, {"browser_harness", "pydoll"}, "disabled", "disabled"),
    ],
)
def test_backend_selection_never_imports_a_package(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    python_supported: bool,
    ready: set[str],
    expected: str,
    reason: str,
) -> None:
    seen = []

    def package(name: str) -> str | None:
        seen.append(name)
        return "/private-path/" + name if name in ready else None

    monkeypatch.setattr(browser_backend, "supports_harness", lambda: python_supported)
    monkeypatch.setattr(browser_backend, "_package_path", package)
    selection = browser_backend.select_browser(backend)
    assert selection.selected == expected
    assert selection.reason == reason and selection.hint
    assert "private-path" not in json.dumps(selection.public())
    if backend == "disabled":
        assert seen == []
    if not python_supported or backend == "pydoll":
        assert "browser_harness" not in seen


def test_missing_harness_warns_once_on_demand(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(browser_backend, "supports_harness", lambda: True)
    monkeypatch.setattr(browser_backend, "_package_path", lambda _: None)
    browser_backend._warn_missing.cache_clear()
    with caplog.at_level(logging.WARNING, logger=browser_backend.__name__):
        for _ in range(2):
            result = BrowserHarnessAdapter().status()
            assert result["connected"] is False
            assert "local checkout" in result["error"]
    assert caplog.text.count("browser-harness is not installed") == 1
    browser_backend._warn_missing.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("yolo", [False, True])
@pytest.mark.parametrize("browser", [False, {"backend": "disabled"}])
async def test_disabled_blocks_lookups_and_both_dispatch_paths(
    monkeypatch: pytest.MonkeyPatch,
    browser: Any,
    yolo: bool,
) -> None:
    if yolo:
        monkeypatch.setenv("PENGUIN_YOLO", "1")
    manager = ToolManager({"browser": browser}, lambda *_: None, fast_startup=True)
    context = {"agent_id": "child"}
    manager.agent_policies.register(
        "child",
        default_tools=[
            "browser_open_tab",
            "browser_status",
            "pydoll_browser_navigate",
        ],
    )
    names = manager.get_available_tool_names()
    assert "read_file" in names
    assert {n for n in names if n.startswith(("browser_", "pydoll_"))} == {
        "browser_status"
    }
    manager._tool_aliases["other"] = "browser_open_tab"
    for name in ("browser_open_tab", "pydoll_browser_navigate", "other"):
        with pytest.raises(PermissionError):
            manager.get_tool(name)
        assert manager.get_responses_tools([name], include_web_search=False) == []
        assert (
            json.loads(manager.execute_tool(name, {}, context))["error"]
            == "tool_capability_denied"
        )
        result = await manager.execute_tool_async(name, {}, context=context)
        assert json.loads(result)["error"] == "tool_capability_denied"

    def must_not_attach(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("Disabled status cannot attach to Chrome")

    monkeypatch.setattr(BrowserHarnessAdapter, "_load_modules", must_not_attach)
    result = manager.execute_tool("browser_status", {}, context)
    assert result["backend"]["selected_backend"] == "disabled"
    assert "identity" not in result and "page_info" not in result


def test_explicit_backends_only_allow_their_own_actions() -> None:
    for backend in ("harness", "pydoll"):
        manager = ToolManager(
            {"browser": {"backend": backend}}, lambda *_: None, fast_startup=True
        )
        names = {
            tool["name"]
            for tool in manager.get_responses_tools(include_web_search=False)
        }
        assert "browser_status" in names
        assert ("browser_open_tab" in names) == (backend == "harness")
        assert ("pydoll_browser_navigate" in names) == (backend == "pydoll")
    for key in ("enabled", "use_real_chrome"):
        manager = ToolManager(
            {"browser": {"harness": {key: False}}}, lambda *_: None, fast_startup=True
        )
        assert not manager.has_tool("browser_js")


def test_chrome_denial_is_actionable_without_original_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(browser_backend, "supports_harness", lambda: True)
    monkeypatch.setattr(browser_backend, "_package_path", lambda _: "package")

    def denied(**_kwargs: Any) -> None:
        assert (
            "BROWSER_USE_API_KEY" not in os.environ and "BU_CDP_URL" not in os.environ
        )
        raise PermissionError("private-token")

    adapter = BrowserHarnessAdapter({"ownership_path": str(tmp_path / "owner.json")})
    monkeypatch.setenv("BU_CDP_URL", "private-endpoint")
    monkeypatch.setenv("BROWSER_USE_API_KEY", "private-key")
    monkeypatch.setattr(
        adapter,
        "_load_modules",
        lambda _: (SimpleNamespace(ensure_daemon=denied), None),
    )
    status = adapter.status()
    assert status["connection_state"] == "debugging_denied"
    assert "chrome://inspect" in status["error"]
    assert "private-" not in json.dumps(status)
    assert os.environ["BU_CDP_URL"] == "private-endpoint"
    assert os.environ["BROWSER_USE_API_KEY"] == "private-key"


def test_stale_helper_identity_is_rejected_after_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    monkeypatch.setattr(browser_backend, "supports_harness", lambda: True)
    adapter = BrowserHarnessAdapter({"name": "mine"})
    monkeypatch.setattr(
        importlib, "import_module", lambda _: SimpleNamespace(NAME="someone-else")
    )
    monkeypatch.setattr(importlib, "reload", lambda module: module)
    with pytest.raises(BrowserHarnessUnavailableError) as exc_info:
        adapter._ensure_ready()
    assert exc_info.value.reason == "identity_mismatch"
