"""Skill discovery and activation must stay within the configured directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from penguin.skills.discovery import discover_skills
from penguin.skills.parser import parse_skill_file
from penguin.skills.renderer import list_skill_resources


def _link(link: Path, target: Path) -> None:
    """Create a test link where the operating system allows it."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise


def _manifest(root: Path) -> Path:
    root.mkdir(parents=True)
    manifest = root / "SKILL.md"
    manifest.write_text("---\nname: demo\ndescription: Demo\n---\nHi", encoding="utf-8")
    return manifest


def test_resolved_paths_are_checked_without_symlink_privileges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise resolved-path checks even on hosts that prohibit symlinks."""
    root = tmp_path / "skill"
    skill = parse_skill_file(_manifest(root))
    external = _manifest(tmp_path / "skill-other")
    resource = root / "external.md"
    resource.touch()
    guide = root / "guide.md"
    guide.touch()
    original = Path.resolve

    def redirected(path: Path, strict: bool = False) -> Path:
        if path in {resource, skill.skill_file}:
            return external
        return original(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", redirected)

    assert list_skill_resources(skill) == ["guide.md"]
    skills, diagnostics = discover_skills(
        {"skills": {"scan_paths": {"user": [str(root)]}, "include_bundled": False}}
    )
    assert skills == []
    assert diagnostics[0].code == "invalid_skill_path"


def test_only_contained_resources_are_listed(tmp_path: Path) -> None:
    root = tmp_path / "skill"
    skill = parse_skill_file(_manifest(root))
    guide = root / "guide.md"
    guide.write_text("Guide", encoding="utf-8")
    private = root / ".git" / "config"
    private.parent.mkdir()
    private.write_text("ignored", encoding="utf-8")
    outside = tmp_path / "skill-other" / "secret.md"
    outside.parent.mkdir()
    outside.write_text("secret", encoding="utf-8")
    _link(root / "bad.md", outside)
    _link(root / "bad-folder", outside.parent)
    _link(root / "broken", tmp_path / "missing")
    _link(root / "loop", root / "loop")
    _link(root / "private", private)
    _link(root / "safe.md", guide)

    assert list_skill_resources(skill) == ["guide.md", "safe.md"]
    assert list_skill_resources(skill, max_resources=1) == ["guide.md"]
    assert list_skill_resources(skill, max_resources=0) == []


def test_symlink_manifest_cannot_move_skill_root(tmp_path: Path) -> None:
    scan = tmp_path / "scan"
    scan.mkdir()
    _link(scan / "SKILL.md", _manifest(tmp_path / "outside"))

    skills, diagnostics = discover_skills(
        {"skills": {"scan_paths": {"user": [str(scan)]}, "include_bundled": False}}
    )

    assert skills == []
    assert [issue.code for issue in diagnostics] == ["invalid_skill_path"]
