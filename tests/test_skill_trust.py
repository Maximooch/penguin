"""Skills are static data under explicit, bounded operator-selected roots."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from penguin.config import Config, SkillsConfig
from penguin.config_security import project_settings
from penguin.skills import packages
from penguin.skills.discovery import configured_scan_roots, discover_skills
from penguin.skills.parser import SkillParseError, parse_skill_file

if TYPE_CHECKING:
    from pathlib import Path


def _manifest(root: Path, name: str = "example") -> Path:
    root.mkdir(exist_ok=True, parents=True)
    manifest = root / "SKILL.md"
    manifest.write_text(
        f"---\nname: {name}\ndescription: Example\n---\nInstructions",
        encoding="utf-8",
    )
    return manifest


def _profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    user = tmp_path / "home"
    user.mkdir()
    for var in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(var, str(user))
    return user


@pytest.mark.parametrize(
    "value",
    [
        {"trust_project_skills": "false"},
        {"enabled": "yes"},
        {"include_bundled": 1},
        {"scan_paths": {"user": "abc"}},
        {"scan_paths": {"project": ["../outside"]}},
        {"scan_paths": {"project": [r"..\outside"]}},
        {"scan_paths": {"project": ["$HOME"]}},
        {"scan_paths": {"project": ["~/skills"]}},
        {"scan_paths": {"user": ["//host/share"]}},
        {"scan_paths": {"user": [r"\\host\share"]}},
        {"scan_paths": {"bundled": ["%APPDATA%"]}},
        {"max_scan_depth": -1},
        {"max_skill_dirs": 0},
        {"packages": ["../local"]},
    ],
)
def test_invalid_settings_fail_before_scanning(value: object) -> None:
    with pytest.raises(ValidationError):
        discover_skills({"skills": value})


def test_typed_user_discovery_and_safe_project_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _profile(tmp_path, monkeypatch)
    project = tmp_path / "project"
    _manifest(user / "library" / "one", "user-example")
    _manifest(project / "library" / "two", "fake-user")
    _manifest(project / ".penguin" / "skills" / "three", "project-example")
    monkeypatch.chdir(project)
    config = Config(
        workspace_path=tmp_path,
        skills={"scan_paths": {"user": ["library"]}, "include_bundled": False},
    )
    assert isinstance(config.skills, SkillsConfig)
    assert SkillsConfig.from_config(config.to_dict()) == config.skills
    assert [item.name for item in discover_skills(config)[0]] == ["user-example"]
    trusted = config.skills.model_copy(update={"trust_project_skills": True})
    assert [
        item.name for item in discover_skills(trusted, project_root=project)[0]
    ] == ["project-example", "user-example"]
    settings = {
        "skills": {
            "scan_paths": {
                "project": ["../home", str(user), ".penguin/skills", "$HOME"],
                "user": ["library"],
                "bundled": ["library"],
            },
            "packages": ["spoofed"],
            "max_scan_depth": 32,
        }
    }
    layer = project_settings(
        settings, {"skills": trusted.model_dump()}, project_root=project
    )
    assert layer["skills"] == {"scan_paths": {"project": [".penguin/skills"]}}


def test_absolute_project_roots_require_containment(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _manifest(project / "safe")
    _manifest(tmp_path / "external", "other")
    settings = {
        "skills": {
            "include_bundled": False,
            "trust_project_skills": True,
            "scan_paths": {
                "user": [],
                "project": [str(project / "safe"), str(tmp_path / "external")],
            },
        }
    }
    assert configured_scan_roots(settings, project_root=project) == [
        (project / "safe", "project")
    ]
    assert [
        item.name for item in discover_skills(settings, project_root=project)[0]
    ] == ["example"]


def test_global_limit_and_deterministic_order_across_roots(tmp_path: Path) -> None:
    for root in ("later", "first"):
        _manifest(tmp_path / root / "b", "second")
        _manifest(tmp_path / root / "a", "first")
    settings = {
        "skills": {
            "include_bundled": False,
            "max_skill_dirs": 1,
            "scan_paths": {"user": [str(tmp_path / "first"), str(tmp_path / "later")]},
        }
    }
    skills, issues = discover_skills(settings)
    assert [skill.name for skill in skills] == ["first"]
    assert [issue.code for issue in issues] == ["max_skill_dirs_reached"]


def test_linked_or_oversized_manifest_cannot_be_loaded(tmp_path: Path) -> None:
    path = _manifest(tmp_path / "outside")
    root = tmp_path / "inside"
    root.mkdir()
    (root / "SKILL.md").hardlink_to(path)
    settings = {
        "skills": {"scan_paths": {"user": [str(root)]}, "include_bundled": False}
    }
    skills, issues = discover_skills(settings)
    assert skills == [] and issues[0].code == "invalid_skill_path"
    with pytest.raises(SkillParseError):
        parse_skill_file(root / "SKILL.md")
    (root / "SKILL.md").unlink()
    large = _manifest(root)
    large.write_bytes(large.read_bytes() + b"x" * (256 * 1024))
    with pytest.raises(SkillParseError):
        parse_skill_file(large)


def test_static_package_discovery_never_imports_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path, monkeypatch)
    site = tmp_path / "site-packages"
    _manifest(site / "fixture" / "skill")
    (site / "fixture" / "__init__.py").write_text("raise AssertionError('imported')")
    metadata = site / "fixture_skills-1.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: fixture-skills\nVersion: 1\n")
    entries = metadata / "entry_points.txt"
    entries.write_text("[penguin.skills]\nexample = fixture.skill\n")
    (metadata / "RECORD").write_text("fixture/skill/SKILL.md,,\n")
    monkeypatch.setattr(packages, "_installed_roots", lambda: [str(site)])
    monkeypatch.setattr(
        packages.metadata.EntryPoint, "load", lambda *_: pytest.fail("imported")
    )
    config = {"skills": {"include_bundled": False, "scan_paths": {"user": []}}}
    assert discover_skills(config) == ([], [])
    config["skills"]["packages"] = ["fixture-skills"]
    found, errors = discover_skills(config)
    assert not errors and [(item.name, item.source) for item in found] == [
        ("example", "package")
    ]
    entries.write_text("[penguin.skills]\nexample = fixture.skill:execute\n")
    assert discover_skills(config)[1][0].code == "invalid_skill_package"
    entries.write_text("[penguin.skills]\nother = fixture.skill\n")
    found, errors = discover_skills(config)
    assert found == [] and errors[0].code == "invalid_skill"
    entries.write_text("[penguin.skills]\nexample = fixture.skill\n")
    (metadata / "RECORD").write_text("unrelated/file.txt,,\n")
    assert discover_skills(config)[1][0].code == "invalid_skill_package"


def test_directory_alias_cannot_redirect_discovery_or_cached_resources(
    tmp_path: Path,
) -> None:
    from penguin.skills.renderer import list_skill_resources

    project = tmp_path / "project"
    root = project / ".penguin" / "skills"
    manifest = _manifest(root)
    skill = parse_skill_file(manifest)
    external = tmp_path / "outside"
    _manifest(external, "external")
    (external / "outside.txt").write_text("private")
    root.rename(tmp_path / "original")
    try:
        root.symlink_to(external, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        import _winapi

        _winapi.CreateJunction(str(external), str(root))
    assert list_skill_resources(skill) == []
    skills, issues = discover_skills(
        {
            "skills": {
                "include_bundled": False,
                "scan_paths": {"user": []},
                "trust_project_skills": True,
            },
        },
        project_root=project,
    )
    assert not skills and issues[0].code == "scan_root_not_directory"


def test_activation_excludes_protected_resource_names(tmp_path: Path) -> None:
    from penguin.skills.renderer import list_skill_resources

    skill = parse_skill_file(_manifest(tmp_path))
    for name in ("docs.md", ".env", "PRIVATE.KEY", ".env.example"):
        (tmp_path / name).write_text("sample")
    assert list_skill_resources(skill) == [".env.example", "docs.md"]
