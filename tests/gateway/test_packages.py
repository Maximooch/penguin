"""Skill installation is explicit. Discovery alone never imports Python code."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import typer
import yaml
from typer.testing import CliRunner

from penguin.cli.skill_packages import attach_package_commands, include_package_metadata
from penguin.security.permission_engine import Operation
from penguin.security.tool_permissions import TOOL_OPERATION_MAP
from penguin.skills import packages
from penguin.skills.manager import SkillManager
from penguin.skills.registration import register_installed
from penguin.tools.tool_manager import ToolManager


def catalog(project: Path, *, trust: bool = False) -> SkillManager:
    settings = {"include_bundled": False, "trust_project_skills": trust}
    return SkillManager({"skills": settings}, project_root=project)


def fake_registry() -> Any:
    return SimpleNamespace(
        tools=[{"name": "read_file"}],
        get_tool_aliases=lambda: {"read": "read_file"},
        register_tool_spec=Mock(),
    )


@pytest.mark.parametrize(
    "name", ["", ".", "../a", "a/../../b", "A", "abc-", "b" * 65, "x\\unsafe"]
)
def test_names_are_portable(project: Path, name: str) -> None:
    with pytest.raises(ValueError):
        packages.create(name, project)
    with pytest.raises(ValueError):
        packages.remove(name)


def test_scaffold_catalog_and_tool_dispatch(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = packages.create("demo-skill", project)
    (source / "extra.md").write_text("unrelated")
    (source / "requirements.txt").write_text("package-not-installed==123")
    tool = "skill_demo_skill_echo"
    target = packages.install(str(source))
    assert target == Path.home() / ".penguin" / "skills" / "demo-skill"
    with pytest.raises(FileExistsError):
        packages.install(str(source))
    assert (target / "requirements.txt").is_file()
    assert not (target / "extra.md").exists()
    skills = catalog(project)
    payload = skills.list_payload()
    include_package_metadata(payload)
    assert payload["skills"][0]["package"] == {
        "version": "0.1.0",
        "author": "Local developer",
        "tools": [tool],
    }
    manager = ToolManager({}, Mock(), fast_startup=True)
    existing = set(sys.modules)
    with ExitStack() as resources:
        assert register_installed(manager, skills, resources) == ["demo-skill"]
        assert tool in {spec["name"] for spec in manager.get_tools()}
        # Registration cannot grant a new handler permission to run. Simulate
        # a host explicitly classifying the reviewed, in-process echo fixture.
        assert tool not in TOOL_OPERATION_MAP
        denied = manager.execute_tool(
            tool, {"text": "blocked"}, context={"permission_mode": "read_only"}
        )
        assert json.loads(denied)["error"] == "permission_denied"
        monkeypatch.setitem(TOOL_OPERATION_MAP, tool, [Operation.PROCESS_INSPECT])
        assert manager.execute_tool(tool, {"text": "exact output"}) == "exact output"
        loaded = {
            k for k in set(sys.modules) - existing if k.startswith("_penguin_skill_")
        }
        assert loaded
        assert not (target / "__pycache__").exists()
    assert not loaded.intersection(sys.modules)
    packages.remove("demo-skill")
    assert source.is_dir() and not target.exists()
    skills.refresh()
    assert not skills.catalog()


def test_trusted_project_requires_receipt_and_matching_copy(project: Path) -> None:
    marker = project / "executed"
    source = packages.create("local", project)
    init = source / "__init__.py"
    init.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + init.read_text()
    )
    unmanaged = project / ".penguin" / "skills" / "local"
    shutil.copytree(source, unmanaged)
    registry = fake_registry()
    with ExitStack() as resources:
        trusted = catalog(project, trust=True)
        assert trusted.get("local")
        assert not register_installed(registry, trusted, resources)
        with pytest.raises(ValueError, match="No managed installation"):
            packages.remove("local", project=project)
        assert unmanaged.is_dir() and not marker.exists()
        shutil.rmtree(unmanaged)
        target = packages.install(str(source), project=project)
        assert not catalog(project).get("local")
        assert not marker.exists()
        assert register_installed(
            registry, catalog(project, trust=True), resources
        ) == ["local"]
        assert marker.exists()
        marker.unlink()
    with ExitStack() as resources:
        (target / "tools" / "echo.py").write_text("raise RuntimeError('changed')")
        assert not register_installed(registry, catalog(project, trust=True), resources)
        assert not marker.exists()
    with pytest.raises(ValueError, match="changed"):
        packages.remove("local", project=project)
    assert target.exists()


def test_unmanaged_files_and_folders_are_preserved(project: Path) -> None:
    target = packages.install(str(packages.create("test", project)))
    folder = target / "notes"
    folder.mkdir()
    with pytest.raises(ValueError, match="Unmanaged"):
        packages.remove("test")
    important = folder / "draft.txt"
    important.write_text("preserve")
    with pytest.raises(ValueError, match="Unmanaged"):
        packages.remove("test")
    assert important.read_text() == "preserve"


@pytest.mark.parametrize(
    "mutation", ["wrong-name", "duplicate", "missing", "oversized", "invalid"]
)
def test_bad_manifest_is_rejected_before_install(project: Path, mutation: str) -> None:
    source = packages.create("bad", project)
    manifest = source / "skill.yml"
    data = yaml.safe_load(manifest.read_text())
    if mutation == "wrong-name":
        data["name"] = "example"
    elif mutation == "duplicate":
        data["tools"] *= 2
    elif mutation == "missing":
        (source / "__init__.py").unlink()
    elif mutation == "oversized":
        data["author"] = "x" * 65537
    else:
        data["tools"] = ["!"]
    manifest.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError):
        packages.install(str(source))
    assert not catalog(project).catalog()


@pytest.mark.parametrize(
    "conflict", ["read_file", "read", "mcp__custom", "extra", "broken", "invalid_spec"]
)
def test_broken_registrations_are_isolated_and_atomic(
    project: Path, conflict: str
) -> None:
    source = packages.create("bad", project)
    init = source / "__init__.py"
    if conflict == "broken":
        init.write_text("raise SystemExit(1)")
    elif conflict == "extra":
        init.write_text(init.read_text().replace("skill_bad_echo", "other"))
    elif conflict == "invalid_spec":
        init.write_text(
            init.read_text().replace('"type": "object"', '"type": object()')
        )
    else:
        init.write_text(init.read_text().replace("skill_bad_echo", conflict))
        manifest = source / "skill.yml"
        manifest.write_text(manifest.read_text().replace("skill_bad_echo", conflict))
    packages.install(str(source))
    packages.install(str(packages.create("good", project)))
    manager = fake_registry()
    with ExitStack() as resources:
        assert register_installed(manager, catalog(project), resources) == ["good"]
        manager.register_tool_spec.assert_called_once()
        assert manager.register_tool_spec.call_args.args[0].name == "skill_good_echo"


def test_reject_unsafe_urls_and_clone_public_git(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = packages.create("reviewed", project)
    url = "https://example.test/owner/skill.git"
    calls = []

    def clone(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert args[:2] == ["git", "clone"] and args[-3:-1] == ["--", url]
        assert "--depth=1" in args and "--no-recurse-submodules" in args
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kw["env"]["GIT_ALLOW_PROTOCOL"] == "https"
        assert "OPENAI_API_KEY" not in kw["env"]
        shutil.copytree(origin, args[-1])
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setenv("OPENAI_API_KEY", "simulation")
    monkeypatch.setattr(packages.subprocess, "run", clone)
    for invalid in (
        "http://example.test/skill",
        "file:///tmp/bad",
        "https://password@example.test/skill",
    ):
        with pytest.raises(ValueError, match="HTTPS"):
            packages.install(invalid)
    assert not calls
    assert packages.install(url).name == "reviewed"
    assert len(calls) == 1


def test_install_rollback_without_receipt(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = packages.create("demo", project)
    monkeypatch.setattr(
        packages, "atomic_write_text", Mock(side_effect=OSError("disk full"))
    )
    with pytest.raises(OSError, match="disk full"):
        packages.install(str(source))
    assert source.is_dir() and not catalog(project).catalog()


def test_linked_python_is_not_copied(project: Path) -> None:
    source = packages.create("demo", project)
    try:
        (source / "tools" / "copy.py").symlink_to(source / "__init__.py")
    except OSError:
        pytest.skip("Creating symlinks requires additional privileges on this host")
    with pytest.raises(ValueError, match="links"):
        packages.install(str(source))


def test_package_cli_project_scope(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project)
    app = typer.Typer()
    attach_package_commands(app)
    runner = CliRunner()
    assert runner.invoke(app, ["create", "sample"]).exit_code == 0
    assert runner.invoke(app, ["create", "sample"]).exit_code != 0
    package = project / "penguin-skill-sample"
    assert runner.invoke(app, ["install", str(project / "missing")]).exit_code != 0
    result = runner.invoke(app, ["install", os.fspath(package), "--project"])
    assert result.exit_code == 0 and "trust_project_skills" in result.stdout
    assert (project / ".penguin" / "skills" / "sample").is_dir()
    assert runner.invoke(app, ["remove", "sample"]).exit_code != 0
    assert runner.invoke(app, ["remove", "sample", "--project"]).exit_code == 0
    assert package.exists()


def test_package_listing_handles_plain_bundled_and_broken_files(project: Path) -> None:
    path = packages.create("broken", project)
    (path / "skill.yml").write_text("invalid: [", encoding="utf-8")
    payload = {
        "skills": [
            {"path": str(project), "source": "user"},
            {"path": str(path), "source": "bundled"},
            {"path": str(path), "source": "user"},
        ]
    }
    include_package_metadata(payload)
    plain, bundled, broken = payload["skills"]
    assert "package_error" not in plain and "package_error" not in bundled
    assert broken["package_error"] == "Invalid package manifest"
