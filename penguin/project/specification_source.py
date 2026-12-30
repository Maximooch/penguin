"""Read a bounded Markdown specification from one explicit source."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from penguin.security.scoped_paths import execution_roots
from penguin.tools.core.file_reads import open_no_follow

from .exceptions import ValidationError
from .markdown import MAX_MARKDOWN_BYTES

__all__ = ["read_specification"]


def _source_path(spec_path: str, roots: tuple[Path, ...] | None) -> Path:
    if not spec_path or spec_path.startswith(("//", "\\\\")) or "\0" in spec_path:
        raise ValidationError("Expected a local Markdown file")
    path = Path(spec_path)
    if (
        path.suffix.lower() not in {".md", ".markdown"}
        or (path.anchor and not path.is_absolute())
        or any(
            part in {"..", ".", ""} or part.endswith((" ", ".")) or ":" in part
            for part in path.parts
            if part != path.anchor
        )
    ):
        raise ValidationError("Expected a local .md or .markdown file")
    if roots is None:
        path = path.expanduser().absolute()
    else:
        if not roots:
            raise ValidationError("A configured project root is required")
        if not path.is_absolute():
            path = roots[0] / path
        relative = next(
            (path.relative_to(root) for root in roots if path.is_relative_to(root)),
            None,
        )
        if not relative or any(
            part.startswith(".")
            or part.lower()
            in {"conversations", "sessions", "server-logs", "credentials", "memory"}
            for part in relative.parts
        ):
            raise ValidationError(
                "Expected a Markdown file inside the permitted project root"
            )
    allowed = execution_roots()
    if allowed is not None and not any(path.is_relative_to(root) for root in allowed):
        raise ValidationError("Specification outside the execution roots")
    return path


def read_specification(
    *,
    spec_path: str | None,
    markdown_content: str | None,
    roots: tuple[Path, ...] | None,
) -> tuple[str, str]:
    """Select exactly one source. Only a local CLI caller may omit roots."""
    if (spec_path is None) == (markdown_content is None):
        raise ValidationError("Provide exactly one of spec_path or markdown_content.")
    if markdown_content is not None:
        return markdown_content, "inline_markdown"
    path = _source_path(spec_path or "", roots)
    try:
        with open_no_follow(path) as descriptor:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValidationError("Expected an ordinary single-link Markdown file")
            if info.st_size > MAX_MARKDOWN_BYTES:
                raise ValidationError("The Markdown file exceeds 512 KiB")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                data = stream.read(MAX_MARKDOWN_BYTES + 1)
        if len(data) > MAX_MARKDOWN_BYTES:
            raise ValidationError("The Markdown file exceeds 512 KiB")
        return data.decode("utf-8-sig"), str(path)
    except FileNotFoundError as exc:
        raise FileNotFoundError("The specified Markdown file was not found.") from exc
    except (UnicodeError, ValueError, OSError) as exc:
        raise ValidationError("Unable to read an ordinary UTF-8 Markdown file") from exc
