"""Optional browser-harness backend tools.

This module is intentionally import-safe when browser-harness is not installed.
The actual browser_harness package is imported lazily at execution time so
Penguin's base install and Python 3.10 users are not penalized.
"""
from __future__ import annotations

import datetime
import hashlib
import importlib
import importlib.metadata
import json
import logging
import os
import re
import socket
import threading
import typing
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context_dict
from penguin.tools import browser_backend
from penguin.tools.browser_open import open_tab_bounded
from penguin.tools.browser_harness_ownership import BrowserHarnessOwnershipStore

if typing.TYPE_CHECKING:
    from collections.abc import Iterator

_HELPERS_LOCK = threading.RLock()
logger = logging.getLogger(__name__)


class BrowserHarnessUnavailableError(RuntimeError):
    """Raised when the optional browser-harness backend cannot be used."""

    def __init__(self, message: str, *, reason: str = "daemon_unavailable"):
        super().__init__(message)
        self.reason = reason


def _slug(value: str) -> str:
    value = value.strip() or "default"
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value)[:80] or "default"


def _wait_for_document(helpers: Any, timeout: float) -> tuple[bool, str | None]:
    """Check the actual document if the harness missed the load event."""
    try:
        if helpers.wait_for_load(timeout=timeout):
            return True, "complete"
    except TimeoutError:
        logger.debug("Browser load event timed out after %.2fs", timeout)
    try:
        state = helpers.js("document.readyState")
    except (AttributeError, OSError, RuntimeError, ValueError):
        logger.debug("Document state unavailable after load timeout", exc_info=True)
        return False, None
    # An interactive document can still be waiting for images or app data.
    if state in ("loading", "interactive", "complete"):
        return state == "complete", state
    return False, None


class BrowserHarnessAdapter:
    """Small adapter around browser-harness helpers and daemon startup."""

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        execution_context: Optional[Dict[str, Any]] = None,
    ):
        self.config = config or {}
        self.execution_context = (
            execution_context or get_current_execution_context_dict()
        )
        # Isolated navigation runs on its own thread without the request's
        # context variables. Capture the verified principal before handing off.
        self._owner = approval_owner()

    @property
    def session_id(self) -> Optional[str]:
        value = self.config.get("session_id") or self.execution_context.get(
            "session_id"
        )
        return str(value) if value else None

    @property
    def agent_id(self) -> Optional[str]:
        value = self.config.get("agent_id") or self.execution_context.get(
            "agent_id"
        )
        return str(value) if value else None

    @property
    def name(self) -> str:
        configured = self.config.get("name") or self.config.get("bu_name")
        if self._owner:
            # A configured name can collide across credentials, truncation or
            # punctuation. Keep configured names and principals out of telemetry.
            scope = json.dumps(
                [self._owner, self.session_id, self.agent_id, configured]
            )
            suffix = hashlib.blake2s(
                scope.encode(), digest_size=12, person=b"pgn-brws"
            ).hexdigest()
            return f"penguin-{suffix}"
        if configured:
            return _slug(str(configured))
        if self.session_id or self.agent_id:
            identity = ":".join(
                part for part in ["penguin", self.session_id, self.agent_id] if part
            )
            return _slug(identity)
        return _slug(os.environ.get("BU_NAME", "penguin-default"))

    @property
    def started_by_penguin(self) -> bool:
        return bool(self.config.get("started_by_penguin", True))

    @property
    def skills_dir(self) -> Optional[str]:
        value = self.config.get("skills_dir")
        if value is None:
            # Backward-compatible read only. New config must use skills_dir.
            value = self.config.get("agent_workspace")
        return str(value) if value else None

    @property
    def screenshot_max_dim(self) -> int:
        return int(self.config.get("screenshot_max_dim", 1800))

    @property
    def domain_skills_enabled(self) -> bool:
        return bool(self.config.get("domain_skills"))

    @property
    def ownership_path(self) -> str:
        value = self.config.get("ownership_path")
        if value:
            return str(Path(str(value)).expanduser())
        return str(BrowserHarnessOwnershipStore.default_path())

    @property
    def ownership_store(self) -> BrowserHarnessOwnershipStore:
        return BrowserHarnessOwnershipStore(self.ownership_path)

    @staticmethod
    def _distribution_version(*names: str) -> Optional[str]:
        for name in names:
            try:
                return importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                continue
        return None

    @property
    def _harness_enabled(self) -> bool:
        return bool(
            self.config.get("backend", "auto") in {"auto", "harness"}
            and self.config.get("enabled", True)
            and self.config.get("use_real_chrome", True)
        )

    def backend_diagnostics(self) -> Dict[str, Any]:
        selection = browser_backend.select_browser(
            self.config.get("backend", "auto"),
            harness_enabled=self._harness_enabled,
            warn=True,
        )
        harness_path = selection.harness_path
        pydoll_path = selection.pydoll_path
        return {
            "contract": "penguin-browser-tools-v1",
            **selection.public(),
            "browser_harness": {
                "importable": harness_path is not None,
                "package_path": harness_path,
                "version": self._distribution_version(
                    "browser-harness", "browser_harness"
                ),
                "pypi_published": False,
                "python_requires": (
                    ">=3.11 for browser-harness; Penguin supports >=3.10,<3.13"
                ),
                "install_hint": (
                    "browser-harness is not published on PyPI. Install "
                    "penguin-ai[browser] for the PyDoll fallback, then install "
                    "browser-harness from a local checkout/source tree into the "
                    "same environment."
                ),
            },
            "pydoll_fallback": {
                "importable": pydoll_path is not None,
                "package_path": pydoll_path,
                "version": self._distribution_version("pydoll-python", "pydoll"),
                "tool_prefix": "pydoll_browser_*",
            },
        }

    def _base_env(self) -> Dict[str, str]:
        env = {"BU_NAME": self.name}
        env["PENGUIN_BROWSER_OWNED"] = "1" if self.started_by_penguin else "0"
        if self.session_id:
            env["PENGUIN_SESSION_ID"] = self.session_id
        if self.agent_id:
            env["PENGUIN_AGENT_ID"] = self.agent_id
        if self.skills_dir:
            env["BH_AGENT_WORKSPACE"] = str(Path(self.skills_dir).expanduser())
        if self.domain_skills_enabled:
            env["BH_DOMAIN_SKILLS"] = "1"
        if self.config.get("cdp_url"):
            env["BU_CDP_URL"] = str(self.config["cdp_url"])
        if self.config.get("cdp_ws"):
            env["BU_CDP_WS"] = str(self.config["cdp_ws"])
        if self.config.get("tmp_dir"):
            env["BH_TMP_DIR"] = str(Path(str(self.config["tmp_dir"])).expanduser())
        return env

    def _domain_skill_roots(self) -> List[Path]:
        roots: List[Path] = []
        configured = self.config.get("domain_skill_roots") or []
        if isinstance(configured, (str, Path)):
            configured = [configured]
        for root in configured:
            roots.append(Path(str(root)).expanduser())
        if self.skills_dir:
            roots.append(Path(self.skills_dir).expanduser() / "domain-skills")
        bundled_root = (
            Path(__file__).resolve().parents[1]
            / "bundled_skills"
            / "browser"
            / "domain-skills"
        )
        roots.append(bundled_root)
        deduped: List[Path] = []
        seen = set()
        for root in roots:
            key = str(root)
            if key not in seen:
                deduped.append(root)
                seen.add(key)
        return deduped

    @staticmethod
    def _domain_candidate_slugs(url: str) -> List[str]:
        parsed = urlparse(url if "://" in url else f"https://{url}")
        hostname = (parsed.hostname or "").lower().strip(".")
        if hostname.startswith("www."):
            hostname = hostname[4:]
        if not hostname:
            return []

        labels = [label for label in hostname.split(".") if label]
        candidates = [hostname.replace(".", "-")]
        if len(labels) >= 2:
            candidates.append(labels[-2])
        if len(labels) >= 3:
            candidates.append("-".join(labels[-3:-1]))
        candidates.extend(labels[:-1])

        deduped: List[str] = []
        for candidate in candidates:
            slug = _slug(candidate.lower())
            if slug and slug not in deduped:
                deduped.append(slug)
        return deduped

    def domain_skill_matches(self, url: str) -> Dict[str, Any]:
        parsed = urlparse(url if "://" in url else f"https://{url}")
        hostname = (parsed.hostname or "").lower().strip(".")
        if hostname.startswith("www."):
            hostname = hostname[4:]
        payload: Dict[str, Any] = {
            "enabled": self.domain_skills_enabled,
            "hostname": hostname,
            "matches": [],
        }
        if not self.domain_skills_enabled or not hostname:
            return payload

        candidate_slugs = self._domain_candidate_slugs(url)
        roots = self._domain_skill_roots()
        payload["candidate_slugs"] = candidate_slugs
        payload["searched_roots"] = [str(root) for root in roots]

        matches = []
        for root in roots:
            if not root.exists():
                continue
            for slug in candidate_slugs:
                directory = root / slug
                if not directory.is_dir():
                    continue
                files = sorted(str(path) for path in directory.glob("*.md"))
                matches.append(
                    {
                        "slug": slug,
                        "path": str(directory),
                        "files": files,
                    }
                )
        payload["matches"] = matches
        return payload

    def _load_modules(self, env: Optional[Dict[str, str]] = None):
        if not self._harness_enabled or not browser_backend.supports_harness():
            raise BrowserHarnessUnavailableError(
                "Chrome attachment is disabled in user settings."
                if not self._harness_enabled
                else browser_backend.HARNESS_UNSUPPORTED,
                reason=(
                    "harness_disabled"
                    if not self._harness_enabled
                    else "unsupported_python"
                ),
            )
        for key, value in (env or {}).items():
            os.environ[key] = value
        try:
            admin = importlib.import_module("browser_harness.admin")
            helpers = importlib.import_module("browser_harness.helpers")
            expected_name = (env or {}).get("BU_NAME")
            if (
                expected_name
                and getattr(admin, "NAME", expected_name) != expected_name
            ):
                admin = importlib.reload(admin)
            if (
                expected_name
                and getattr(helpers, "NAME", expected_name) != expected_name
            ):
                helpers = importlib.reload(helpers)
            if expected_name and any(
                getattr(module, "NAME", expected_name) != expected_name
                for module in (admin, helpers)
            ):
                raise BrowserHarnessUnavailableError(
                    "The browser daemon identity does not match. Check BU_NAME "
                    "and retry from the original Penguin session and agent.",
                    reason="identity_mismatch",
                )
        except ImportError as exc:
            raise BrowserHarnessUnavailableError(
                browser_backend.HARNESS_INSTALL, reason="harness_missing"
            ) from exc
        return admin, helpers

    def _ensure_ready_unlocked(self):
        env = self._base_env()
        admin, helpers = self._load_modules(env)
        try:
            admin.ensure_daemon(name=self.name, env=env)
        except Exception as exc:
            if isinstance(exc, PermissionError):
                raise BrowserHarnessUnavailableError(
                    "Chrome denied remote debugging. Review the permission in "
                    "chrome://inspect/#remote-debugging for the local connection.",
                    reason="debugging_denied",
                ) from exc
            raise BrowserHarnessUnavailableError(
                "Browser daemon unavailable. Check that Chrome is running and "
                "allows remote debugging at chrome://inspect/#remote-debugging.",
                reason="daemon_unavailable",
            ) from exc
        if self.started_by_penguin:
            self.ownership_store.record_started(self.identity())
        return helpers

    @contextmanager
    def _helper_scope(self) -> Iterator[None]:
        """Keep legacy helper reloads bound to one identity and restore its env."""
        with _HELPERS_LOCK:
            environment = self._base_env()
            keys = set(environment) | {
                "BROWSER_USE_API_KEY",
                "BU_CDP_URL",
                "BU_CDP_WS",
                "BH_AGENT_WORKSPACE",
                "BH_DOMAIN_SKILLS",
                "BH_TMP_DIR",
                "PENGUIN_SESSION_ID",
                "PENGUIN_AGENT_ID",
            }
            before = {key: os.environ.get(key) for key in keys}
            try:
                for key in keys - environment.keys():
                    os.environ.pop(key, None)
                yield
            finally:
                for key, value in before.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def _ensure_ready(self):
        with self._helper_scope():
            return self._ensure_ready_unlocked()

    def identity(self) -> Dict[str, Any]:
        return {
            "backend": "browser-harness",
            "bu_name": self.name,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "skills_dir": self.skills_dir,
            "domain_skills_enabled": self.domain_skills_enabled,
            "started_by_penguin": self.started_by_penguin,
            "ownership_path": self.ownership_path,
            "env": {
                key: value
                for key, value in self._base_env().items()
                if key not in {"BU_CDP_URL", "BU_CDP_WS"}
            },
        }

    def status(self, include_page: bool = True) -> Dict[str, Any]:
        diagnostics = self.backend_diagnostics()
        if diagnostics["selected_backend"] != "browser-harness":
            response: dict[str, Any] = {
                "result": diagnostics["hint"],
                "backend": diagnostics,
                "connected": None,
                "connection_state": "not_checked",
            }
            if self._harness_enabled:
                response.update(
                    identity=self.identity(),
                    connected=False,
                    connection_state="unavailable",
                    error=diagnostics["hint"],
                )
            return response
        ownership_record = self.ownership_store.get(self.name)
        payload: Dict[str, Any] = {
            "result": "Browser harness status",
            "identity": self.identity(),
            "ownership": {
                "owned_by_penguin": bool(
                    ownership_record and ownership_record.get("started_by_penguin")
                ),
                "record": ownership_record,
                "path": self.ownership_path,
            },
            "python": {"executable": os.sys.executable},
            "host": {"hostname": socket.gethostname()},
            "backend": diagnostics,
        }
        try:
            with self._helper_scope():
                helpers = self._ensure_ready_unlocked()
                info = helpers.page_info() if include_page else None
        except BrowserHarnessUnavailableError as exc:
            payload.update(connected=False, error=str(exc), connection_state=exc.reason)
            return payload
        except (OSError, RuntimeError, ValueError):
            payload.update(
                connected=False,
                connection_state="daemon_unavailable",
                error="Chrome page unavailable. Recheck the daemon connection.",
            )
            return payload

        payload.update(connected=True, connection_state="connected")
        if include_page:
            payload["page_info"] = info
            if isinstance(info, dict):
                payload["domain_skills"] = self.domain_skill_matches(
                    info.get("url", "")
                )
        return payload

    def cleanup(
        self,
        owned_only: bool = True,
        force: bool = False,
        name: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Stop a browser-harness daemon and drop its ownership record.

        Holds the helpers lock like every other harness call: cleanup reloads
        the harness modules for its target and rewrites ``BU_NAME``, which
        would otherwise repoint a call in progress at another daemon.
        """
        with self._helper_scope():
            return self._cleanup_unlocked(owned_only, force, name, dry_run)

    def _cleanup_unlocked(
        self,
        owned_only: bool,
        force: bool,
        name: str | None,
        dry_run: bool,
    ) -> dict[str, Any]:
        target_name = _slug(name or self.name)
        if self._owner and (target_name != self.name or force or not owned_only):
            return {
                "error": "Cleanup requires this session's Penguin-owned daemon."
            }
        record = self.ownership_store.get(target_name)
        owned_by_penguin = bool(record and record.get("started_by_penguin"))

        if owned_only and not owned_by_penguin:
            return {
                "error": (
                    "Refusing to clean up browser-harness daemon without "
                    "Penguin ownership record"
                ),
                "target": target_name,
                "owned_only": owned_only,
                "owned_by_penguin": False,
                "ownership_path": self.ownership_path,
            }

        if not owned_by_penguin and not force:
            return {
                "error": (
                    "Refusing to clean up non-owned browser-harness daemon "
                    "without force=true"
                ),
                "target": target_name,
                "owned_only": owned_only,
                "owned_by_penguin": False,
                "ownership_path": self.ownership_path,
            }

        if dry_run:
            return {
                "result": "Browser cleanup dry run",
                "target": target_name,
                "would_cleanup": True,
                "owned_by_penguin": owned_by_penguin,
                "record": record,
                "ownership_path": self.ownership_path,
            }

        env = self._base_env()
        env["BU_NAME"] = target_name
        admin, _helpers = self._load_modules(env)
        try:
            admin.restart_daemon(target_name)
        except Exception as exc:
            return {
                "error": (
                    "Failed to clean up browser-harness daemon "
                    f"{target_name}: {exc}"
                ),
                "target": target_name,
                "owned_by_penguin": owned_by_penguin,
                "ownership_path": self.ownership_path,
            }

        removed = self.ownership_store.remove(target_name)
        return {
            "result": "Browser harness daemon cleanup completed",
            "target": target_name,
            "owned_by_penguin": owned_by_penguin,
            "removed_record": removed,
            "ownership_path": self.ownership_path,
        }

    def open_tab(
        self,
        url: str,
        wait: bool = True,
        timeout: float = 15.0,
        operation_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Open one tab under a wall-clock deadline, including helper startup."""
        if not self._harness_enabled or not browser_backend.supports_harness():
            return {"status": "error", "error": self.backend_diagnostics()["hint"]}
        return open_tab_bounded(
            self, url, wait, timeout, operation_timeout, _HELPERS_LOCK
        )

    def page_info(self) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            info = helpers.page_info()
        return {
            "result": "Browser page info",
            "page_info": info,
            "domain_skills": self.domain_skill_matches(info.get("url", "")),
            "backend": "browser-harness",
            "identity": self.identity(),
        }

    def screenshot(
        self,
        full: bool = False,
        max_dim: Optional[int] = None,
        output_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        directory = Path(
            output_dir
            or self.config.get("screenshot_dir")
            or Path.cwd() / "screenshots"
        )
        directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = directory / f"browser_harness_screenshot_{timestamp}.png"
        resolved_max_dim = self.screenshot_max_dim if max_dim is None else max_dim

        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            saved_path = helpers.capture_screenshot(
                path=str(filepath),
                full=full,
                max_dim=resolved_max_dim,
            )

        path = Path(saved_path)
        if not path.exists():
            return {"error": f"Screenshot was not saved: {saved_path}"}
        size_bytes = path.stat().st_size
        return {
            "result": (
                "Screenshot captured: "
                f"filepath={path} image_path={path} size_bytes={size_bytes}. "
                "Use read_image on this path when visual inspection is needed."
            ),
            "filepath": str(path),
            "artifact": {
                "type": "image",
                "mime_type": "image/png",
                "path": str(path),
                "image_path": str(path),
                "backend": "browser-harness",
            },
            "timestamp": timestamp,
            "backend": "browser-harness",
            "full": full,
            "max_dim": resolved_max_dim,
            "size_bytes": size_bytes,
        }

    def click(
        self,
        x: float,
        y: float,
        button: str = "left",
        clicks: int = 1,
        return_page_info: bool = True,
    ) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            helpers.click_at_xy(x, y, button=button, clicks=clicks)
            page_info = helpers.page_info() if return_page_info else None
        result: Dict[str, Any] = {
            "result": "Clicked browser coordinates",
            "x": x,
            "y": y,
            "button": button,
            "clicks": clicks,
            "backend": "browser-harness",
        }
        if return_page_info:
            result["page_info"] = page_info
        return result

    def type_text(self, text: str) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            helpers.type_text(text)
        return {
            "result": "Typed text",
            "text_length": len(text),
            "backend": "browser-harness",
        }

    def press_key(self, key: str, modifiers: int = 0) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            helpers.press_key(key, modifiers=modifiers)
        return {
            "result": "Pressed key",
            "key": key,
            "modifiers": modifiers,
            "backend": "browser-harness",
        }

    def fill_input(
        self,
        selector: str,
        text: str,
        clear_first: bool = True,
        timeout: float = 0.0,
    ) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            helpers.fill_input(
                selector,
                text,
                clear_first=clear_first,
                timeout=timeout,
            )
        return {
            "result": "Filled input",
            "selector": selector,
            "text_length": len(text),
            "clear_first": clear_first,
            "backend": "browser-harness",
        }

    def wait(
        self,
        mode: str = "load",
        timeout: float = 15.0,
        selector: Optional[str] = None,
        visible: bool = False,
        idle_ms: int = 500,
        seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        state = None
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            if mode == "load":
                ok, state = _wait_for_document(helpers, timeout)
            elif mode == "element":
                if not selector:
                    return {"error": "browser_wait mode='element' requires selector"}
                ok = helpers.wait_for_element(
                    selector,
                    timeout=timeout,
                    visible=visible,
                )
            elif mode == "network_idle":
                ok = helpers.wait_for_network_idle(timeout=timeout, idle_ms=idle_ms)
            elif mode == "sleep":
                duration = seconds if seconds is not None else timeout
                helpers.wait(duration)
                ok = True
            else:
                return {
                    "error": (
                        "browser_wait mode must be one of: "
                        "load, element, network_idle, sleep"
                    )
                }
        return {
            "result": "Wait completed" if ok else "Wait timed out",
            "ok": bool(ok),
            "ready_state": state,
            "mode": mode,
            "timeout": timeout,
            "backend": "browser-harness",
        }

    def js(
        self,
        expression: str,
        target_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            value = helpers.js(expression, target_id=target_id)
        return {
            "result": "JavaScript evaluated",
            "value": value,
            "backend": "browser-harness",
        }

    def list_tabs(self, include_chrome: bool = False) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            tabs = helpers.list_tabs(include_chrome=include_chrome)
            current = helpers.current_tab()
        return {
            "result": "Listed browser tabs",
            "tabs": tabs,
            "current_tab": current,
            "backend": "browser-harness",
        }

    def switch_tab(self, target_id: str) -> Dict[str, Any]:
        with self._helper_scope():
            helpers = self._ensure_ready_unlocked()
            session_id = helpers.switch_tab(target_id)
            info = helpers.page_info()
        return {
            "result": "Switched browser tab",
            "target_id": target_id,
            "session_id": session_id,
            "page_info": info,
            "backend": "browser-harness",
        }


class BrowserHarnessStatusTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(self, include_page: bool = True) -> Dict[str, Any]:
        return _runtime_adapter(self.config).status(include_page=include_page)


class BrowserHarnessCleanupTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        owned_only: bool = True,
        force: bool = False,
        name: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).cleanup(
            owned_only=owned_only,
            force=force,
            name=name,
            dry_run=dry_run,
        )


def _runtime_adapter(config: Optional[Dict[str, Any]] = None) -> BrowserHarnessAdapter:
    return BrowserHarnessAdapter(
        config=config,
        execution_context=get_current_execution_context_dict(),
    )


class BrowserHarnessOpenTabTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        url: str,
        wait: bool = True,
        timeout: float = 15.0,
        operation_timeout: float | None = None,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).open_tab(
            url=url,
            wait=wait,
            timeout=timeout,
            operation_timeout=operation_timeout,
        )


class BrowserHarnessPageInfoTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(self) -> Dict[str, Any]:
        return _runtime_adapter(self.config).page_info()


class BrowserHarnessScreenshotTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        full: bool = False,
        max_dim: Optional[int] = None,
        output_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).screenshot(
            full=full,
            max_dim=max_dim,
            output_dir=output_dir,
        )


class BrowserHarnessClickTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        x: float,
        y: float,
        button: str = "left",
        clicks: int = 1,
        return_page_info: bool = True,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).click(
            x,
            y,
            button,
            clicks,
            return_page_info,
        )


class BrowserHarnessTypeTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(self, text: str) -> Dict[str, Any]:
        return _runtime_adapter(self.config).type_text(text)


class BrowserHarnessKeyTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(self, key: str, modifiers: int = 0) -> Dict[str, Any]:
        return _runtime_adapter(self.config).press_key(key, modifiers=modifiers)


class BrowserHarnessFillTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        selector: str,
        text: str,
        clear_first: bool = True,
        timeout: float = 0.0,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).fill_input(
            selector,
            text,
            clear_first,
            timeout,
        )


class BrowserHarnessWaitTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        mode: str = "load",
        timeout: float = 15.0,
        selector: Optional[str] = None,
        visible: bool = False,
        idle_ms: int = 500,
        seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).wait(
            mode,
            timeout,
            selector,
            visible,
            idle_ms,
            seconds,
        )


class BrowserHarnessJsTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(
        self,
        expression: str,
        target_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _runtime_adapter(self.config).js(expression, target_id=target_id)


class BrowserHarnessListTabsTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(self, include_chrome: bool = False) -> Dict[str, Any]:
        return _runtime_adapter(self.config).list_tabs(include_chrome=include_chrome)


class BrowserHarnessSwitchTabTool:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}

    def execute(self, target_id: str) -> Dict[str, Any]:
        return _runtime_adapter(self.config).switch_tab(target_id=target_id)


__all__ = [
    "BrowserHarnessAdapter",
    "BrowserHarnessClickTool",
    "BrowserHarnessFillTool",
    "BrowserHarnessJsTool",
    "BrowserHarnessKeyTool",
    "BrowserHarnessListTabsTool",
    "BrowserHarnessOpenTabTool",
    "BrowserHarnessPageInfoTool",
    "BrowserHarnessScreenshotTool",
    "BrowserHarnessStatusTool",
    "BrowserHarnessSwitchTabTool",
    "BrowserHarnessTypeTool",
    "BrowserHarnessUnavailableError",
    "BrowserHarnessWaitTool",
]
