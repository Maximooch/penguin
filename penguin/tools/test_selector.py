"""Fast L0/L1 selective test picker: map git diffs to impacted test files.

Prevents agents from running all ~3,800 tests (60s+) when verifying a 1-3 file
change. Uses three deterministic, sub-50ms signals:

1. Changed test files under ``tests/`` are selected directly.
2. Module-stem matching (``penguin/tools/arbiter.py`` -> ``test_*arbiter*.py``).
3. Lightweight import-graph matching across ``tests/**/test_*.py``.

Can be invoked as a declarative Penguin tool (``select_tests``) or from CLI:
``uv run python -m penguin.tools.test_selector [--run] [--base HEAD]``
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Optional

from penguin.system.tool_environment import build_tool_environment
from penguin.tools.arbiter import ToolConcurrencyClass
from penguin.tools.spec_registry import ToolSpec

__all__ = [
    "TestSelectionResult",
    "build_select_tests_spec",
    "changed_files_from_git",
    "select_impacted_tests",
]

_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+(penguin(?:\.[A-Za-z0-9_]+)*)\s+import|import\s+(penguin(?:\.[A-Za-z0-9_]+)*))",
    re.MULTILINE,
)


@dataclass(frozen=True)
class TestSelectionResult:
    """Selected tests and recommended fast pytest invocation."""

    changed_files: list[str]
    selected_tests: list[str]
    total_test_files: int
    reasons: dict[str, list[str]] = field(default_factory=dict)
    xdist_available: bool = False
    testmon_available: bool = False

    def recommended_command(self, *, use_testmon: bool = False) -> str:
        """Build the fastest local pytest command for the selected tests."""
        if not self.selected_tests:
            if use_testmon and self.testmon_available:
                return "uv run pytest -q --testmon"
            if self.xdist_available:
                return "uv run pytest -q -n auto"
            return "uv run pytest -q"
        flags: list[str] = ["-q"]
        if use_testmon and self.testmon_available:
            flags.append("--testmon")
        elif self.xdist_available and len(self.selected_tests) >= 3:
            flags.extend(["-n", "auto"])
        joined = " ".join(self.selected_tests)
        return f"uv run pytest {' '.join(flags)} {joined}"

    def to_dict(self) -> dict[str, Any]:
        skipped_pct = (
            (1.0 - (len(self.selected_tests) / self.total_test_files)) * 100.0
            if self.total_test_files > 0
            else 0.0
        )
        return {
            "changed_files": self.changed_files,
            "selected_tests": self.selected_tests,
            "selected_count": len(self.selected_tests),
            "total_test_files": self.total_test_files,
            "skipped_pct": round(max(0.0, skipped_pct), 1),
            "xdist_available": self.xdist_available,
            "testmon_available": self.testmon_available,
            "recommended_command": self.recommended_command(),
            "reasons": self.reasons,
        }


def changed_files_from_git(
    repo_root: str | Path,
    *,
    base_ref: str = "HEAD",
) -> list[str]:
    """Return tracked modified + untracked workspace files relative to ``repo_root``."""
    root = Path(repo_root).expanduser().resolve()
    files: set[str] = set()
    try:
        diff_proc = subprocess.run(
            ["git", "diff", "--name-only", base_ref],
            cwd=root,
            env=build_tool_environment(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in diff_proc.stdout.splitlines():
            cleaned = line.strip()
            if cleaned:
                files.add(cleaned)
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=root,
            env=build_tool_environment(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in untracked.stdout.splitlines():
            cleaned = line.strip()
            if cleaned:
                files.add(cleaned)
    except Exception:
        return []
    return sorted(files)


def _path_to_module(rel_path: str) -> Optional[str]:
    path = Path(rel_path)
    if path.suffix != ".py":
        return None
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or parts[0] != "penguin":
        return None
    return ".".join(parts)


def select_impacted_tests(
    repo_root: str | Path,
    *,
    changed_files: Optional[Sequence[str]] = None,
    base_ref: str = "HEAD",
    max_tests: int = 25,
) -> TestSelectionResult:
    """Select the minimal set of test files under ``tests/`` impacted by changes."""
    root = Path(repo_root).expanduser().resolve()
    tests_dir = root / "tests"
    all_test_files = (
        sorted(
            str(p.relative_to(root))
            for p in tests_dir.rglob("test_*.py")
            if p.is_file()
        )
        if tests_dir.exists()
        else []
    )
    changed = (
        [str(p).strip() for p in changed_files if str(p).strip()]
        if changed_files is not None
        else changed_files_from_git(root, base_ref=base_ref)
    )

    xdist_ok = importlib.util.find_spec("xdist") is not None
    testmon_ok = importlib.util.find_spec("testmon") is not None

    if not changed or not all_test_files:
        return TestSelectionResult(
            changed_files=changed,
            selected_tests=[],
            total_test_files=len(all_test_files),
            reasons={},
            xdist_available=xdist_ok,
            testmon_available=testmon_ok,
        )

    changed_modules: dict[str, str] = {}
    changed_stems: dict[str, str] = {}
    reasons: dict[str, list[str]] = {}
    scores: dict[str, int] = {}

    for rel in changed:
        norm = rel.lstrip("./")
        if norm in all_test_files:
            scores[norm] = scores.get(norm, 0) + 100
            reasons.setdefault(norm, []).append("changed_test_file")
            continue
        mod = _path_to_module(norm)
        if mod:
            changed_modules[mod] = norm
            stem = Path(norm).stem
            if stem and stem not in {"__init__", "runtime", "utils", "types", "base"}:
                changed_stems[stem] = norm

    if changed_modules or changed_stems:
        for test_rel in all_test_files:
            test_path = root / test_rel
            test_name_l = test_path.name.lower()
            for stem, src_rel in changed_stems.items():
                if stem.lower() in test_name_l:
                    scores[test_rel] = scores.get(test_rel, 0) + 25
                    reasons.setdefault(test_rel, []).append(f"stem:{src_rel}")
            try:
                content = test_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            imported_mods = {
                m.group(1) or m.group(2)
                for m in _IMPORT_RE.finditer(content)
                if (m.group(1) or m.group(2))
            }
            for mod, src_rel in changed_modules.items():
                parent_mod = mod.rsplit(".", 1)[0] if "." in mod else mod
                leaf = mod.rsplit(".", 1)[-1]
                direct_hit = any(
                    imp == mod or imp.startswith(f"{mod}.") for imp in imported_mods
                )
                parent_hit = (
                    parent_mod in imported_mods
                    and re.search(rf"\b{re.escape(leaf)}\b", content) is not None
                )
                if direct_hit:
                    scores[test_rel] = scores.get(test_rel, 0) + 50
                    reasons.setdefault(test_rel, []).append(f"imports:{src_rel}")
                elif parent_hit:
                    scores[test_rel] = scores.get(test_rel, 0) + 30
                    reasons.setdefault(test_rel, []).append(f"from_pkg:{src_rel}")

    ranked = sorted(scores.keys(), key=lambda t: (-scores[t], t))[: max(1, max_tests)]
    trimmed_reasons = {t: sorted(set(reasons.get(t, []))) for t in ranked}
    return TestSelectionResult(
        changed_files=changed,
        selected_tests=ranked,
        total_test_files=len(all_test_files),
        reasons=trimmed_reasons,
        xdist_available=xdist_ok,
        testmon_available=testmon_ok,
    )


def build_select_tests_spec(tool_manager: Any) -> ToolSpec:
    """Create declarative ``select_tests`` ``ToolSpec`` for fast targeted verification."""

    def _handler(tool_input: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        root = (
            tool_input.get("directory")
            or context.get("directory")
            or context.get("project_root")
            or getattr(tool_manager, "_file_root", None)
            or "."
        )
        raw_paths = tool_input.get("changed_files")
        changed = (
            [str(p) for p in raw_paths]
            if isinstance(raw_paths, list) and raw_paths
            else None
        )
        base_ref = str(tool_input.get("base_ref") or "HEAD")
        max_tests = int(tool_input.get("max_tests") or 20)
        res = select_impacted_tests(
            root,
            changed_files=changed,
            base_ref=base_ref,
            max_tests=max_tests,
        )
        return res.to_dict()

    return ToolSpec(
        name="select_tests",
        description=(
            "Select only the test files impacted by git diff or explicit changed "
            "files so you can run targeted pytest in ~1-3s instead of the full suite."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "changed_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of changed repo-relative paths. Defaults to git diff + untracked files.",
                },
                "base_ref": {
                    "type": "string",
                    "default": "HEAD",
                    "description": "Git base ref when inspecting git diff.",
                },
                "max_tests": {
                    "type": "integer",
                    "default": 20,
                    "description": "Maximum number of ranked test files to return.",
                },
            },
        },
        handler=_handler,
        concurrency=ToolConcurrencyClass.READ_ONLY,
        mutates_state=False,
        requires_approval=False,
        parallel_safe=True,
        risk="low",
        profiles=frozenset({"full", "core"}),
    )


def _main(argv: Sequence[str]) -> int:
    run_now = "--run" in argv
    args = [a for a in argv if a != "--run"]
    changed = args if args else None
    result = select_impacted_tests(Path.cwd(), changed_files=changed)
    print(json.dumps(result.to_dict(), indent=2))
    if run_now and result.selected_tests:
        cmd = [sys.executable, "-m", "pytest", "-q"]
        if result.xdist_available and len(result.selected_tests) >= 3:
            cmd.extend(["-n", "auto"])
        cmd.extend(result.selected_tests)
        return subprocess.call(cmd, env=build_tool_environment())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
