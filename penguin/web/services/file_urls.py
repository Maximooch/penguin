"""Decode local chat attachments without treating a URL authority as a path."""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

__all__ = ["local_file_url"]


def local_file_url(value: str) -> str | None:
    """Return a native absolute path for local file URLs, rejecting network paths."""
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "file":
            return None
        path = parsed.path
        if parsed.netloc and parsed.netloc.casefold() != "localhost":
            # Older senders concatenate file:// with a native Windows path.
            # urlsplit then places the drive, or even the full path, in netloc.
            if os.name != "nt" or not re.fullmatch(
                r"[a-zA-Z]:(?:[/\\].*)?", parsed.netloc
            ):
                return None
            path = parsed.netloc + path
        if not path:
            return None
        native = url2pathname(path)
        if (
            "\x00" in native
            or native.startswith(("//", "\\\\"))
            or not Path(native).is_absolute()
        ):
            return None
        return str(Path(native))
    except (ValueError, OSError, UnicodeError):
        return None
