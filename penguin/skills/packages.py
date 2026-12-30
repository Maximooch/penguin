"""Install reviewed skill packages without running Python or dependency hooks."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from penguin.skills.parser import parse_skill_file
from penguin.system.atomic_storage import atomic_write_text
from penguin.system.tool_environment import build_tool_environment

__all__ = ["Manifest", "create", "install", "read_manifest", "remove", "verified_copy"]

_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_TOOL = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")]
_CONTENT_LIMIT = 8 * 1024 * 1024
_FILES = {"SKILL.md", "skill.yml", "__init__.py", "requirements.txt"}


class Manifest(BaseModel):
    """Metadata and the exact tool names the package promises to register."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str
    version: str = Field(min_length=1, max_length=80)
    author: str = Field(min_length=1, max_length=200)
    tools: list[_TOOL] = Field(min_length=1, max_length=64)


def _check_name(name: str) -> str:
    """Validate one portable directory component before joining any paths."""
    if not _NAME.fullmatch(name) or Path(name).is_reserved():
        raise ValueError("Use a lowercase skill name with letters, numbers and hyphens")
    return name


def _root(project: Path | None) -> Path:
    """Keep executable installations separate from arbitrary discovery roots."""
    target = (project or Path.home()).resolve() / ".penguin" / "skills"
    if target.resolve() != target:
        raise ValueError("Cannot manage skills through linked directories")
    return target


def _receipt(path: Path) -> Path:
    """Keep local approval independent of repository-controlled files."""
    key = hashlib.sha256(os.fsencode(str(path))).hexdigest()
    return Path.home() / ".penguin" / "installed-skills" / f"{key}.sha256"


def read_manifest(path: Path) -> Manifest:
    """Check package metadata and SKILL.md agree before importing any code."""
    metadata = path / "skill.yml"
    if (
        metadata.is_symlink()
        or not metadata.is_file()
        or metadata.stat().st_size > 65536
    ):
        raise ValueError("Expected a skill.yml file no larger than 64 KiB")
    data = yaml.safe_load(metadata.read_text(encoding="utf-8"))
    manifest = Manifest.model_validate(data)
    if _check_name(manifest.name) != parse_skill_file(path / "SKILL.md").name:
        raise ValueError("skill.yml and SKILL.md must declare the same name")
    if len(set(manifest.tools)) != len(manifest.tools):
        raise ValueError("Duplicate tool name in skill.yml")
    if not (path / "__init__.py").is_file():
        raise ValueError("Package requires __init__.py with register(tool_manager)")
    return manifest


def _walk_error(error: OSError) -> None:
    """An unreadable directory cannot safely be verified or removed."""
    raise error


def _snapshot(
    source: Path, destination: Path | None, *, installing: bool = False
) -> str:
    """Hash and optionally stage exactly the bytes to be imported or removed."""
    digest = hashlib.sha256()
    total = 0
    count = 0
    if not source.is_dir() or source.resolve() != source:
        raise ValueError("Expected an unlinked skill directory")
    for base, dirs, files in os.walk(source, onerror=_walk_error):
        root = Path(base)
        dirs.sort()
        if installing:
            dirs[:] = [
                name for name in dirs if name not in {".git", "__pycache__", ".venv"}
            ]
        elif not dirs and not files:
            raise ValueError("Unmanaged empty directory in installed skill")
        for name in [*dirs, *files]:
            path = root / name
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("Skill packages cannot contain links")
        for name in sorted(files):
            path = root / name
            relative = path.relative_to(source)
            if relative.as_posix() not in _FILES and not (
                relative.parts[0] == "tools" and path.suffix == ".py"
            ):
                if installing:
                    continue
                raise ValueError("Unmanaged files in skill directory")
            count += 1
            if count > 256 or not path.is_file():
                raise ValueError("Invalid package or too many files")
            with path.open("rb") as stream:
                data = stream.read(_CONTENT_LIMIT - total + 1)
            total += len(data)
            if total > _CONTENT_LIMIT:
                raise ValueError("Skill package exceeds 8 MiB")
            digest.update(
                relative.as_posix().encode() + b"\0" + hashlib.sha256(data).digest()
            )
            if destination:
                output = destination / relative
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(data)
    return digest.hexdigest()


def _clone(url: str, destination: Path) -> Path:
    """Fetch a public HTTPS Git repository without prompting or recursing."""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise ValueError("Use a local directory or public HTTPS Git URL")
    # Public clones need no provider tokens, credential helpers or user Git
    # filters. Keep the platform paths Git needs on both Windows and POSIX.
    allowed = {"PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
    env = {
        key: value
        for key, value in build_tool_environment().items()
        if key.upper() in allowed
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https",
        GIT_LFS_SKIP_SMUDGE="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    result = subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--depth=1",
            "--no-recurse-submodules",
            "--",
            url,
            str(destination),
        ],
        env=env,
        timeout=120,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("Could not clone the skill repository")
    return destination


def install(source: str, *, project: Path | None = None) -> Path:
    """Install a trusted local package or HTTPS repository without executing it.

    Args:
        source: Directory or public repository URL.
        project: Explicit project root, or None for user installation.

    Returns:
        The installed directory. Existing content is never replaced.
    """
    root = _root(project)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        stage = Path(temp).resolve()
        path = (
            _clone(source, stage / "repo")
            if "://" in source
            else Path(os.path.abspath(Path(source).expanduser()))
        )
        if root.is_relative_to(path):
            raise ValueError("Install a skill directory, not its parent workspace")
        package = stage / "package"
        package.mkdir()
        digest = _snapshot(path, package, installing=True)
        manifest = read_manifest(package)
        target = root / manifest.name
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"Skill directory already exists: {target}")
        receipt = _receipt(target)
        receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        package.rename(target)
        try:
            atomic_write_text(receipt, digest)
        except OSError:
            target.rename(package)
            raise
        return target


def verified_copy(path: Path, destination: Path) -> Manifest | None:
    """Copy an explicitly installed package to a clean import tree and verify it."""
    receipt = _receipt(path)
    if not receipt.is_file():
        return None
    if _snapshot(path, destination) != receipt.read_text(encoding="ascii"):
        raise ValueError("Installed skill changed. Review and reinstall it.")
    return read_manifest(destination)


def remove(name: str, *, project: Path | None = None) -> None:
    """Only delete a package installed by this operator with unchanged contents."""
    path = _root(project) / _check_name(name)
    receipt = _receipt(path)
    if not receipt.is_file():
        raise ValueError(f"No managed installation for {name}")
    if _snapshot(path, None) != receipt.read_text(encoding="ascii"):
        raise ValueError("Installed files changed. Preserve edits and remove manually.")
    receipt.unlink()
    shutil.rmtree(path)


def create(name: str, directory: Path) -> Path:
    """Scaffold a working Python skill with a small, side-effect-free tool."""
    root = directory / f"penguin-skill-{_check_name(name)}"
    root.mkdir()
    (root / "tools").mkdir()
    tool = "skill_" + name.replace("-", "_")[:52] + "_echo"
    manifest = Manifest(
        name=name, version="0.1.0", author="Local developer", tools=[tool]
    )
    (root / "skill.yml").write_text(
        yaml.safe_dump(manifest.model_dump(), sort_keys=False), encoding="utf-8"
    )
    (root / "SKILL.md").write_text(
        f'---\nname: "{name}"\ndescription: Echo text using the {name} tool.\n---\n\n'
        f"Use {tool} when the user asks you to repeat text verbatim.\n",
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text("", encoding="utf-8")
    (root / "tools" / "__init__.py").write_text(
        "__all__: list[str] = []\n", encoding="utf-8"
    )
    (root / "tools" / "echo.py").write_text(
        'from typing import Any\n\n__all__ = ["echo"]\n\n\n'
        "def echo(arguments: dict[str, Any], context: dict[str, Any]) -> str:\n"
        '    """Return the supplied text verbatim."""\n'
        '    return str(arguments["text"])\n',
        encoding="utf-8",
    )
    (root / "__init__.py").write_text(
        "from typing import Any\n\nfrom penguin.tools.spec_registry import ToolSpec\n\n"
        'from .tools.echo import echo\n\n__all__ = ["register"]\n\n\n'
        "def register(tool_manager: Any) -> None:\n"
        '    """Declare tools through the Penguin registry."""\n'
        "    tool_manager.register_tool_spec(\n"
        "        ToolSpec(\n"
        f'            name="{tool}",\n'
        '            description="Repeat text verbatim.",\n'
        "            input_schema={\n"
        '                "type": "object",\n'
        '                "properties": {"text": {"type": "string"}},\n'
        '                "required": ["text"],\n'
        "            },\n"
        "            handler=echo,\n"
        "            mutates_state=False,\n"
        "            requires_approval=False,\n"
        "        )\n"
        "    )\n",
        encoding="utf-8",
    )
    return root
