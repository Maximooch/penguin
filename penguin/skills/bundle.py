"""Read untrusted static skill bundles into a bounded, validated snapshot."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import stat
import struct
import tarfile
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from penguin.skills.parser import SkillParseError, parse_skill_text, validate_skill_name
from penguin.skills.paths import (
    IGNORED_DIRECTORIES,
    directory_names,
    ordinary_directory,
)
from penguin.tools.core.file_reads import open_no_follow

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "MAX_ARCHIVE",
    "Bundle",
    "BundleError",
    "archive_bundle",
    "directory_bundle",
    "local_bundle",
    "safe_name",
    "scaffold",
    "validate_bundle",
]

MAX_ARCHIVE = 16 * 1024 * 1024
_MAX_TOTAL = 12 * 1024 * 1024
_MAX_FILE = 2 * 1024 * 1024
_MAX_ENTRIES = 512


class BundleError(ValueError):
    """A bundle cannot be accepted without weakening a safety constraint."""


@dataclass(frozen=True, repr=False)
class Bundle:
    """Immutable content used for review, verification and final publication."""

    name: str
    description: str
    files: tuple[tuple[str, bytes], ...]
    digest: str

    @property
    def size(self) -> int:
        return sum(len(data) for _, data in self.files)


def safe_name(name: str) -> str:
    """A package name is also a single portable directory component."""
    if validate_skill_name(name) != name or PureWindowsPath(name).is_reserved():
        raise BundleError("Choose a portable skill name")
    return name


def _parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if (
        len(parts) > 20
        or len(name) > 220
        or any(
            not part
            or part in {".", ".."}
            or part.endswith((" ", "."))
            or PureWindowsPath(part).is_reserved()
            or any(
                char in '<>:"\\|?*' or unicodedata.category(char).startswith("C")
                for char in part
            )
            for part in parts
        )
    ):
        raise BundleError("Unsafe or unsupported path in skill bundle")
    return parts


def _key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _checked_read(path: Path, limit: int) -> bytes:
    with open_no_follow(path) as descriptor:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BundleError("Only unlinked regular files may be installed")
        if info.st_size > limit:
            raise BundleError("Skill file exceeds the size limit")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise BundleError("Skill file changed while reading")
        return data


def _source_entries(root: Path, *, exact: bool) -> Iterator[tuple[str, bytes | None]]:
    pending = [root]
    remaining = _MAX_ENTRIES
    while pending:
        parent = pending.pop()
        names = directory_names(parent, remaining)
        if exact and not names:
            raise BundleError("Cannot archive an empty skill directory")
        remaining -= len(names)
        for name in names:
            path = parent / name
            relative = path.relative_to(root).as_posix()
            _parts(relative)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise BundleError("Skill bundle includes an indirect path")
            if stat.S_ISDIR(info.st_mode):
                if name.casefold() in IGNORED_DIRECTORIES:
                    if exact:
                        raise BundleError(
                            "Cannot remove a skill with ignored directories"
                        )
                    continue
                yield relative, None
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                yield relative, _checked_read(path, _MAX_FILE)
            else:
                raise BundleError("Skill bundle contains a special file")


def _zip_entries(contents: bytes) -> Iterator[tuple[str, bytes | None]]:
    # ZipFile materializes its entire central directory before yielding members.
    # Bound both declared count and byte size, including forged undercounts.
    end = contents.rfind(b"PK\x05\x06", max(0, len(contents) - 65557))
    if end < 0 or len(contents) - end < 22:
        raise BundleError("Invalid ZIP directory")
    count, size, offset = struct.unpack_from("<HII", contents, end + 10)
    if count > _MAX_ENTRIES or size > 1024 * 1024:
        raise BundleError("Too many ZIP entries or excessive directory metadata")
    if offset + size != end:
        raise BundleError("Invalid ZIP directory offsets")
    with zipfile.ZipFile(io.BytesIO(contents)) as archive:
        for item in archive.infolist():
            kind = stat.S_IFMT(item.external_attr >> 16)
            if (
                kind not in {0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG}
                or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or item.flag_bits & 1
                or item.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                or item.orig_filename != item.filename
                or item.file_size > _MAX_FILE
            ):
                raise BundleError("Unsupported or oversized ZIP member")
            if item.is_dir():
                yield item.filename[:-1], None
            else:
                with archive.open(item) as stream:
                    yield item.filename, stream.read(_MAX_FILE + 1)


def _tar_entries(contents: bytes) -> Iterator[tuple[str, bytes | None]]:
    if contents.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(contents)) as stream:
            contents = stream.read(MAX_ARCHIVE + 1)
        if len(contents) > MAX_ARCHIVE:
            raise BundleError("Expanded archive exceeds the size limit")
    with tarfile.open(fileobj=io.BytesIO(contents), mode="r:") as archive:
        for index, item in enumerate(archive):
            if index >= _MAX_ENTRIES:
                raise BundleError("Too many TAR entries")
            # tar -C directory . emits a root entry and ./-prefixed children.
            name = item.name.removeprefix("./")
            if item.isdir():
                if name not in {".", ""}:
                    yield name, None
            elif item.isreg() and not item.issparse() and 0 <= item.size <= _MAX_FILE:
                stream = archive.extractfile(item)
                if stream is None:
                    raise BundleError("Unreadable TAR member")
                with stream:
                    yield name, stream.read(_MAX_FILE + 1)
            else:
                raise BundleError("Unsupported or oversized TAR member")


def _snapshot(
    entries: Iterator[tuple[str, bytes | None]],
) -> dict[tuple[str, ...], bytes]:
    """Reject ambiguous trees, including case-folded file/directory collisions."""
    files: dict[tuple[str, ...], bytes] = {}
    names: dict[str, str] = {}
    directories: set[str] = set()
    declared: set[str] = set()
    total = 0
    for index, (path, data) in enumerate(entries):
        if index >= _MAX_ENTRIES:
            raise BundleError("Too many skill entries")
        parts = _parts(path)
        if path in declared or (data is not None and path in directories):
            raise BundleError("Conflicting skill filenames")
        declared.add(path)
        for depth in range(1, len(parts) + 1):
            prefix = parts[:depth]
            name = "/".join(prefix)
            if names.setdefault(_key(name), name) != name or prefix in files:
                raise BundleError("Ambiguous skill paths")
            if prefix != parts or data is None:
                directories.add(name)
        if data is not None:
            total += len(data)
            if total > _MAX_TOTAL or len(data) > _MAX_FILE:
                raise BundleError("Skill bundle exceeds size limits")
            files[parts] = data
    return files


def _bundle(
    files: dict[tuple[str, ...], bytes],
    prefix: tuple[str, ...] = (),
    *,
    digest: str | None = None,
) -> Bundle:
    from penguin.security.protected_paths import ProtectedPaths

    protection = ProtectedPaths(())
    root = Path.home() / ".penguin" / "skills"
    selected: dict[str, bytes] = {}
    for parts, data in files.items():
        if parts[: len(prefix)] != prefix:
            continue
        relative = parts[len(prefix) :]
        path = "/".join(relative)
        if (
            not path
            or IGNORED_DIRECTORIES.intersection(part.casefold() for part in relative)
            or protection.denies(root.joinpath(*relative), (root,))
            or (relative[-1].casefold() == "skill.md" and path != "SKILL.md")
        ):
            raise BundleError("Unexpected nested manifest or protected resource")
        selected[path] = data
    manifest = selected.get("SKILL.md")
    if not manifest or len(manifest) > 256 * 1024 or b"\0" in manifest:
        raise BundleError("Select a directory with one small SKILL.md")
    try:
        skill = parse_skill_text(
            manifest.decode("utf-8-sig").replace("\r\n", "\n"),
            Path("SKILL.md"),
            source="user",
        )
    except (SkillParseError, UnicodeError) as exc:
        raise BundleError("Invalid UTF-8 skill manifest or frontmatter") from exc
    ordered = tuple(sorted(selected.items()))
    if digest is None:
        hasher = hashlib.sha256()
        for key, value in ordered:
            hasher.update(key.encode("utf-8") + b"\0")
            hasher.update(len(value).to_bytes(8, "big"))
            hasher.update(value)
        digest = hasher.hexdigest()
    return Bundle(safe_name(skill.name), skill.description, ordered, digest)


def archive_bundle(contents: bytes, *, subdir: str | None = None) -> Bundle:
    """Accept ZIP or plain/gzipped TAR, stripping one repository wrapper."""
    if not contents or len(contents) > MAX_ARCHIVE:
        raise BundleError("Empty or oversized archive")
    try:
        read = _zip_entries if contents.startswith(b"PK") else _tar_entries
        files = _snapshot(read(contents))
    except (
        OSError,
        EOFError,
        RecursionError,
        tarfile.TarError,
        zipfile.BadZipFile,
        zlib.error,
    ) as exc:
        raise BundleError("Invalid ZIP or TAR archive") from exc
    prefix = _parts(subdir) if subdir is not None else ()
    if (*prefix, "SKILL.md") not in files and files:
        roots = {path[0] for path in files}
        if len(roots) == 1:
            prefix = (next(iter(roots)), *prefix)
    return _bundle(files, prefix, digest=hashlib.sha256(contents).hexdigest())


def directory_bundle(root: Path, *, exact: bool = False) -> Bundle:
    """Read local files. Exact mode refuses ignored content before removal."""
    try:
        return _bundle(_snapshot(_source_entries(root, exact=exact)))
    except (OSError, OverflowError) as exc:
        raise BundleError("Cannot read a bounded, unlinked skill directory") from exc


def local_bundle(source: Path, *, subdir: str | None = None) -> Bundle:
    """Resolve an operator-selected directory or archive without shell commands."""
    if str(source).startswith(("\\\\", "//")):
        raise BundleError("Network paths are not supported")
    path = source.expanduser().absolute()
    if not ordinary_directory(path.parent):
        raise BundleError("Invalid skill source directory")
    if stat.S_ISDIR(path.lstat().st_mode):
        if subdir is not None:
            path = path.joinpath(*_parts(subdir))
        return directory_bundle(path)
    return archive_bundle(_checked_read(path, MAX_ARCHIVE), subdir=subdir)


def validate_bundle(bundle: Bundle) -> None:
    """Recheck all names and bytes at the storage boundary."""
    checked = _bundle(_snapshot(iter(bundle.files)))
    if bundle.name != checked.name or bundle.files != checked.files:
        raise BundleError("Package does not match the skill manifest")


def scaffold(name: str, description: str | None = None) -> Bundle:
    """Build a valid, editable static manifest for the local operator."""
    import yaml

    safe_name(name)
    metadata = yaml.safe_dump(
        {"name": name, "description": description or f"Use {name} for this workflow."},
        allow_unicode=True,
        sort_keys=False,
    )
    text = (
        f"---\n{metadata}---\n\n# {name}\n\n"
        "Describe the workflow, required inputs and verification steps here.\n"
    )
    return _bundle({("SKILL.md",): text.encode("utf-8")})
