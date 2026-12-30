"""Skill package management commands for the existing skill group."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import typer
import yaml

from penguin.config import get_project_config_paths
from penguin.skills import packages

__all__ = ["attach_package_commands", "include_package_metadata"]


def include_package_metadata(payload: dict[str, Any]) -> None:
    """Enrich the CLI catalog from manifests without importing package code."""
    for skill in payload.get("skills", []):
        path = Path(skill["path"])
        if skill.get("source") == "bundled" or not (path / "skill.yml").exists():
            continue
        try:
            manifest = packages.read_manifest(path)
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            skill["package_error"] = "Invalid package manifest"
            continue
        skill["package"] = manifest.model_dump(exclude={"name"})


def _project(enabled: bool) -> Path | None:
    """Select user scope unless the operator explicitly opts into a project."""
    return get_project_config_paths()["project_root"] if enabled else None


def attach_package_commands(app: typer.Typer) -> None:
    """Register CLI management commands without instantiating a model client."""

    @app.command("create")
    def create(name: str) -> None:
        """Scaffold penguin-skill-NAME with a registered echo tool."""
        try:
            typer.echo(f"Created {packages.create(name, Path.cwd())}")
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc

    @app.command("install")
    def install(source: str, project: bool = False) -> None:
        """Trust and install reviewed Python code from a directory or HTTPS Git URL."""
        try:
            target = packages.install(source, project=_project(project))
        except (OSError, ValueError, subprocess.TimeoutExpired, yaml.YAMLError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        typer.echo(f"Installed {target}. Restart the daemon to load its Python tools.")
        if project:
            typer.echo(
                "Project discovery requires skills.trust_project_skills in config.yml."
            )

    @app.command("remove")
    def remove(name: str, project: bool = False) -> None:
        """Remove a managed package without deleting manually added skills."""
        try:
            packages.remove(name, project=_project(project))
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        typer.echo(f"Removed {name}. Restart the daemon to unload its tools.")
