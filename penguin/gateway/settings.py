"""Dashboard configuration editing and watcher for daemon-owned files."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

import yaml
from pydantic import BaseModel, ConfigDict, Field
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from penguin.config import get_user_config_path
from penguin.gateway.channels import GatewayError
from penguin.system.atomic_storage import atomic_write_text

if TYPE_CHECKING:
    from penguin.system.bootstrap import WorkspaceBootstrap

__all__ = ["ConfigFile", "GatewaySettings", "RuntimeWatcher"]

logger = logging.getLogger(__name__)
_MAX_BYTES = 128 * 1024
_SENSITIVE = re.compile(
    r"(api[-_]?key|secret|password|passwd|credential|authorization|access[-_]?token|"
    r"refresh[-_]?token|private[-_]?key|bearer\s|-----BEGIN|sk-[\w-]{12,}|"
    r"(?:^|[\s_.'\"-])token['\"]?\s*:|://[^\s/]+:[^\s/]+@)",
    flags=re.IGNORECASE,
)


class GatewaySettings(BaseModel):
    """Opt-in MCP transport and bounded background job fan-out."""

    model_config = ConfigDict(strict=True, extra="forbid")
    mcp: bool = False
    concurrency: int = Field(default=4, ge=1, le=16)


def _validate(text: str) -> None:
    """Validate a single YAML mapping without exposing YAML excerpts in errors."""
    if len(text.encode("utf-8")) > _MAX_BYTES:
        raise GatewayError("Configuration exceeds 128 KiB", code="INVALID_CONFIG")
    try:
        data = yaml.safe_load(text)
        if data is None:
            return
        if not isinstance(data, dict) or not all(isinstance(k, str) for k in data):
            raise ValueError("Expected a mapping")
        _check_tree(data, set(), set())
        for key in (
            "api",
            "diagnostics",
            "workspace",
            "security",
            "skills",
            "agents",
            "performance",
            "project",
            "context",
        ):
            if key in data and not isinstance(data[key], dict):
                raise ValueError("Expected a mapping")
        if data.get("model") is not None and not isinstance(data["model"], dict):
            raise ValueError("Expected a model configuration or null")
        if not isinstance(data.get("workspace", {}).get("create_dirs", []), list):
            raise ValueError("Expected a list of workspace directories")
        GatewaySettings.model_validate(data.get("gateway", {}))
    except (ValueError, RecursionError, yaml.YAMLError) as exc:
        raise GatewayError(
            "Invalid YAML or gateway settings", code="INVALID_CONFIG"
        ) from exc


def _check_tree(value: object, active: set[int], checked: set[int]) -> None:
    """Reject recursive YAML aliases before the runtime merges these settings."""
    if not isinstance(value, (dict, list)) or id(value) in checked:
        return
    if id(value) in active:
        raise ValueError("Cyclic YAML")
    active.add(id(value))
    for child in value.values() if isinstance(value, dict) else value:
        _check_tree(child, active, checked)
    active.remove(id(value))
    checked.add(id(value))


class ConfigFile:
    """Edit only the fixed project file using optimistic concurrency control."""

    def __init__(self, project: Path) -> None:
        self.path = project.resolve() / ".penguin" / "config.yml"

    def _read(self) -> str:
        """Reject links and oversized or sensitive files before returning contents."""
        try:
            if self.path.resolve() != self.path:
                raise GatewayError(
                    "Linked configurations must be edited locally", code="CONFIG_LOCKED"
                )
            if not self.path.is_file():
                return ""
            with self.path.open("rb") as source:
                data = source.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise GatewayError(
                    "Configuration exceeds 128 KiB", code="CONFIG_LOCKED"
                )
            text = data.decode("utf-8")
        except (OSError, UnicodeError, RuntimeError) as exc:
            raise GatewayError(
                "Cannot read project configuration", code="CONFIG_LOCKED"
            ) from exc
        if _SENSITIVE.search(text):
            raise GatewayError(
                "Edit files with credentials locally", code="CONFIG_LOCKED"
            )
        return text

    def read(self) -> dict[str, str]:
        """Return a revision suitable for detecting stale dashboard edits."""
        text = self._read()
        return {"text": text, "revision": hashlib.sha256(text.encode()).hexdigest()}

    def save(self, text: str, revision: str) -> dict[str, str]:
        """Validate before atomically replacing the exact revision being edited."""
        _validate(text)
        if _SENSITIVE.search(text):
            raise GatewayError(
                "Keep credentials in the local environment", code="CONFIG_LOCKED"
            )
        if self.read()["revision"] != revision:
            raise GatewayError(
                "Configuration changed. Reload before saving.", code="STALE_CONFIG"
            )
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(self.path, text.replace("\r\n", "\n"))
        return self.read()


class RuntimeWatcher(FileSystemEventHandler):
    """Debounce watchdog notifications and reconcile files created after startup."""

    def __init__(self, project: Path, bootstrap: WorkspaceBootstrap) -> None:
        self.bootstrap = bootstrap
        directory = project / ".penguin"
        self.paths = {
            directory / "config.yml",
            directory / "settings.local.yml",
            get_user_config_path(),
        }
        if override := os.environ.get("PENGUIN_CONFIG_PATH"):
            self.paths.add(Path(override).expanduser().resolve())
        self._changed = Event()
        self._observer = Observer()
        self._last_check = 0.0
        self._pending: float | None = None
        self._reload_requested = False
        self._snapshot = self._stamps()

    def _stamps(self) -> dict[Path, tuple[int, int, int]]:
        """Capture file identity as well as time and size for atomic saves."""
        result = {}
        for path in self.paths:
            try:
                stat = path.stat()
                result[path] = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning("Cannot inspect configuration file %s", path)
        return result

    def start(self) -> None:
        """Watch existing directories without recursing through a whole repository."""
        roots = {path.parent for path in self.paths}
        roots.update({self.bootstrap.directory, self.bootstrap.directory / "agents"})
        for root in roots:
            if root.is_dir() and root.resolve() == root:
                self._observer.schedule(self, str(root), recursive=False)
        self._observer.start()

    def stop(self) -> None:
        """Join the watcher before worker shutdown."""
        self._observer.stop()
        self._observer.join(timeout=3)

    def on_any_event(self, event: FileSystemEvent) -> None:
        """Handle in-place writes, editor rename saves, creation and removal."""
        if event.is_directory or event.event_type not in {
            "created",
            "deleted",
            "modified",
            "moved",
        }:
            return
        for raw in (event.src_path, getattr(event, "dest_path", "")):
            if not raw:
                continue
            path = Path(os.fsdecode(raw))
            if path in self.paths:
                self._changed.set()
            elif self.bootstrap.directory in path.parents:
                self.bootstrap.invalidate()

    def ready(self) -> bool:
        """Keep a valid edit pending until replacement or a subsequent change."""
        now = time.monotonic()
        if self._changed.is_set() or now - self._last_check >= 1:
            self._last_check = now
            self._changed.clear()
            current = self._stamps()
            if current != self._snapshot:
                self._snapshot = current
                self._pending = now
                self._reload_requested = False
        if self._pending is None or now - self._pending < 0.4:
            return self._reload_requested
        self._pending = None
        try:
            for path in self._snapshot:
                with path.open("rb") as source:
                    _validate(source.read(_MAX_BYTES + 1).decode("utf-8"))
        except (OSError, UnicodeError, GatewayError):
            logger.warning(
                "Ignoring invalid config edit. Correct it to reload Penguin."
            )
            return False
        self._reload_requested = True
        return True
