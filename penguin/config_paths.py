"""Resolve user configuration locations without loading project configuration."""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["get_user_config_path"]


def get_user_config_path() -> Path:
    """Return the operator's platform-specific Penguin YAML path."""
    if os.name == "posix":
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    else:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    return base / "penguin" / "config.yml"
