"""Bounded static review hints for skill scripts. No code is executed."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from penguin.skills.bundle import directory_bundle
from penguin.skills.models import SkillDiagnostic

if TYPE_CHECKING:
    from penguin.skills.bundle import Bundle
    from penguin.skills.manager import SkillManager

__all__ = ["review_bundle", "review_catalog"]

_SCRIPT_EXTENSIONS = {
    ".py",
    ".pyw",
    ".js",
    ".mjs",
    ".ts",
    ".sh",
    ".bash",
    ".zsh",
    ".fish",
    ".bat",
    ".cmd",
    ".ps1",
    ".psm1",
    ".vbs",
    ".rb",
    ".php",
    ".pl",
}
_PROGRAM_EXTENSIONS = {".exe", ".dll", ".so", ".dylib", ".com", ".pyd", ".wasm"}
_PATTERNS = {
    "script_process": (
        re.compile(
            r"\b(?:subprocess|popen|os\.system|child_process|start-process|cmd\.exe)\b",
            re.I,
        ),
        "May start another process",
    ),
    "script_dynamic_code": (
        re.compile(
            r"\b(?:eval|exec|compile|invoke-expression|iex|marshal\.loads)\b", re.I
        ),
        "May evaluate code dynamically",
    ),
    "script_network": (
        re.compile(
            r"\b(?:curl|wget|fetch|requests|urllib|httpx|socket|invoke-webrequest|invoke-restmethod)\b|https?://",
            re.I,
        ),
        "May contact a network service",
    ),
    "script_credentials": (
        re.compile(
            r"\b(?:os\.environ|getenv|process\.env|keyring|api_key|access_token|password)\b|\.ssh",
            re.I,
        ),
        "May access environment settings or credentials",
    ),
    "script_delete": (
        re.compile(
            r"\b(?:rm|rmdir|unlink|os\.remove|shutil\.rmtree|remove-item)\b", re.I
        ),
        "May delete files",
    ),
}


def review_bundle(bundle: Bundle, *, source: str = "install") -> list[SkillDiagnostic]:
    """Flag scripts and noteworthy operations without retaining source lines."""
    diagnostics: list[SkillDiagnostic] = []
    for path, data in bundle.files:
        if len(diagnostics) >= 128:
            diagnostics.append(
                SkillDiagnostic(
                    bundle.name,
                    "warning",
                    "review_limit",
                    "Additional findings omitted. Review the entire bundle.",
                    source,
                    bundle.name,
                )
            )
            break
        file = PurePosixPath(path)
        program = file.suffix.lower() in _PROGRAM_EXTENSIONS
        if not (
            program
            or file.suffix.lower() in _SCRIPT_EXTENSIONS
            or "scripts" in file.parts
            or data.startswith(b"#!")
        ):
            continue
        diagnostics.append(
            SkillDiagnostic(
                path,
                "warning",
                "skill_program" if program else "skill_script",
                "Review this executable resource before use",
                source,
                bundle.name,
            )
        )
        if program or b"\0" in data:
            continue
        text = data.decode("utf-8", errors="replace")
        for code, (pattern, message) in _PATTERNS.items():
            hit = pattern.search(text)
            if hit:
                line = text.count("\n", 0, hit.start()) + 1
                diagnostics.append(
                    SkillDiagnostic(
                        path,
                        "warning",
                        code,
                        f"{message} at line {line}",
                        source,
                        bundle.name,
                    )
                )
    return diagnostics


def review_catalog(manager: SkillManager) -> list[SkillDiagnostic]:
    """Scan only on explicit doctor requests. Broken packages stay visible."""
    diagnostics: list[SkillDiagnostic] = []
    scanned = 0
    for index, entry in enumerate(manager.catalog()):
        if index >= 128 or scanned >= 32 * 1024 * 1024 or len(diagnostics) >= 512:
            diagnostics.append(
                SkillDiagnostic(
                    entry.name,
                    "warning",
                    "review_limit",
                    "Doctor scan limit reached. Review remaining skills separately.",
                )
            )
            break
        skill = manager.get(entry.name)
        if skill is None:
            continue
        try:
            bundle = directory_bundle(skill.path)
        except (ValueError, OSError):
            diagnostics.append(
                SkillDiagnostic(
                    entry.name,
                    "warning",
                    "skill_not_scanned",
                    "Review resource paths and sizes before using this skill.",
                    entry.source,
                    entry.name,
                )
            )
        else:
            scanned += bundle.size
            diagnostics.extend(review_bundle(bundle, source=entry.source))
    return diagnostics
