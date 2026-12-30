"""Starter skills ship as metadata-first, individually activated static resources."""

from __future__ import annotations

from importlib.resources import files
from typing import TYPE_CHECKING

import pytest

from penguin.skills import SkillManager
from penguin.skills.scanner import review_catalog

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("name", "trigger", "instruction"),
    [
        ("git", "merge conflict", "git diff --cached --check"),
        ("testing", "flaky test", "barrier or event"),
        ("documentation", "API reference", "heading anchors"),
    ],
)
def test_starter_is_static_and_explicit(
    name: str, trigger: str, instruction: str
) -> None:
    entry = files("penguin").joinpath("bundled_skills", name, "SKILL.md")
    assert entry.is_file()
    manager = SkillManager({"skills": {"scan_paths": {"user": []}}})
    catalog = manager.render_catalog_context()
    assert trigger in catalog and instruction not in catalog
    assert not manager.active_names()
    skill = manager.get(name)
    assert skill is not None and skill.source == "bundled"
    assert not skill.allowed_tools
    assert not [row for row in review_catalog(manager) if row.skill_name == name]
    result = manager.activate(name)
    assert result["status"] == "activated" and instruction in result["content"]
    assert manager.active_names() == [name]


def test_starters_do_not_override_user_skills_or_ignore_opt_out(tmp_path: Path) -> None:
    user = tmp_path / "skills"
    user.mkdir()
    (user / "SKILL.md").write_text(
        "---\nname: git\ndescription: Local Git conventions\n---\nMy instructions.\n",
        encoding="utf-8",
    )
    settings = {"scan_paths": {"user": [str(user)]}}
    manager = SkillManager({"skills": settings})
    selected = manager.activate("git")
    assert selected["skill"]["source"] == "user"
    assert "My instructions." in selected["content"]
    assert any(
        row.code == "duplicate_skill_name" and row.skill_name == "git"
        for row in manager.diagnostics
    )
    disabled = SkillManager({"skills": {**settings, "include_bundled": False}})
    assert [entry.name for entry in disabled.catalog()] == ["git"]
