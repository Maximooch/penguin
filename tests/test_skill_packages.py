"""Storage, review and CLI tests for local and pinned HTTPS static skill bundles."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import sys
import tarfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import httpx
import pytest

from penguin.cli import skill_packages
from penguin.cli.entrypoint import main
from penguin.skills import SkillManager, install as storage, remote
from penguin.skills.bundle import (
    BundleError,
    archive_bundle,
    directory_bundle,
    local_bundle,
    scaffold,
)
from penguin.skills.paths import STAGING_NAME
from penguin.skills.scanner import review_bundle, review_catalog
from tests.multi.responses_wire import block_network

if TYPE_CHECKING:
    from pathlib import Path

_MANIFEST = (
    b"---\nname: demo\ndescription: Sample workflow\n---\n# Local instructions\n"
)
_SCRIPT = (
    b"import os, subprocess, requests\n"
    b"api_key = os.environ.get('UNSAFE_EXAMPLE')\n"
    b"subprocess.run(['echo', 'test'])\n"
    b"eval('example')\nos.remove('example')\n"
)
_REMOTE = "https://github.com/example/skills"


@pytest.fixture(autouse=True)
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    user = tmp_path / "home"
    user.mkdir()
    for var in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(var, str(user))
    block_network(monkeypatch)
    return user / ".penguin"


def _zip(files: dict[str, bytes]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)
    return data.getvalue()


def _link(directory: Path, target: Path) -> None:
    try:
        directory.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(directory))


def _source(root: Path) -> Path:
    source = root / "source"
    (source / "scripts").mkdir(parents=True)
    (source / "SKILL.md").write_bytes(_MANIFEST)
    (source / "scripts" / "run.py").write_bytes(_SCRIPT)
    return source


def test_scaffold_and_reversible_removal(
    profile: Path, capsys: pytest.CaptureFixture
) -> None:
    assert main(["skill", "create", "demo", "--description", "Review: this"]) == 0
    target = profile / "skills" / "demo"
    manifest = (target / "SKILL.md").read_bytes()
    assert SkillManager({}).get("demo").description == "Review: this"
    assert main(["skill", "create", "demo"]) == 1
    assert (target / "SKILL.md").read_bytes() == manifest
    assert main(["skill", "remove", "demo"]) == 0
    assert not target.exists()
    (archive,) = (profile / "removed-skills").glob("*.zip")
    assert archive.is_file()
    assert not list(profile.rglob("SKILL.md"))
    assert str(archive) in capsys.readouterr().out
    assert main(["skill", "install", str(archive)]) == 0
    assert (target / "SKILL.md").read_bytes() == manifest


@pytest.mark.parametrize(
    "name", ["../demo", ".hidden", "A", "name.", "con", "aux", "com1", "a/b", " x"]
)
def test_portable_user_names_are_not_paths(profile: Path, name: str) -> None:
    assert main(["skill", "create", name]) == 1
    assert main(["skill", "remove", name]) == 1
    assert not profile.exists()


def test_scripts_need_review_and_no_code_runs(
    profile: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    source = _source(tmp_path)
    bundle = local_bundle(source)
    assert main(["skill", "install", str(source), "--preview"]) == 0
    assert main(["skill", "install", str(source)]) == 1
    assert main(["skill", "install", str(source), "--sha256", "f" * 64]) == 1
    assert not profile.exists()
    assert main(["skill", "install", str(source), "--sha256", bundle.digest]) == 0
    script = profile / "skills" / "demo" / "scripts" / "run.py"
    assert script.read_bytes() == _SCRIPT
    if os.name == "posix":
        assert stat.S_IMODE(script.stat().st_mode) == 0o600
    diagnostics = review_bundle(bundle)
    assert {d.code for d in diagnostics} == {
        "skill_script",
        "script_credentials",
        "script_process",
        "script_network",
        "script_dynamic_code",
        "script_delete",
    }
    assert {d.code for d in review_catalog(SkillManager({}))} == {
        d.code for d in diagnostics
    }
    output = capsys.readouterr().err
    assert "UNSAFE_EXAMPLE" not in output and bundle.digest in output
    backup = storage.remove("demo")
    assert not script.exists()
    assert local_bundle(backup).files == bundle.files
    assert not list(profile.rglob("*.py"))
    assert SkillManager({}).activate("demo")["status"] == "not_found"


def test_reviewed_bytes_survive_local_changes_and_manual_forgery(
    profile: Path, tmp_path: Path
) -> None:
    source = _source(tmp_path)
    original = local_bundle(source)
    (source / "scripts" / "run.py").write_text("different", encoding="utf-8")
    with pytest.raises(BundleError):
        storage.install(replace(original, files=(*original.files, ("../other", b"x"))))
    with pytest.raises(BundleError):
        storage.install(replace(original, name="other"))
    assert not profile.exists()
    target = storage.install(original)
    assert directory_bundle(target).files == original.files


def test_parallel_installs_do_not_overwrite(profile: Path) -> None:
    one, two = scaffold("demo", "One"), scaffold("demo", "Two")

    def publish(bundle):
        try:
            return storage.install(bundle)
        except BundleError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, (one, two)))
    assert results.count(None) == 1
    index = 1 - results.index(None)
    assert directory_bundle(results[index]).files == (one, two)[index].files


def test_interrupted_publication_remains_undiscoverable(
    profile: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path)
    writer = storage._write

    def interrupted(path: Path, data: bytes) -> None:
        writer(path, data)
        if path.name == "run.py":
            raise OSError("out of space")

    monkeypatch.setattr(storage, "_write", interrupted)
    with pytest.raises(OSError, match="out of space"):
        storage.install(local_bundle(source))
    assert not (profile / "skills" / "demo").exists()
    assert not list(profile.rglob("SKILL.md"))
    staging = profile / STAGING_NAME
    (staging / "SKILL.md").write_bytes(_MANIFEST)
    for path in (staging, profile):
        manager = SkillManager({"skills": {"scan_paths": {"user": [str(path)]}}})
        assert manager.get("demo") is None


def test_unarchived_changes_restore_original_directory(
    profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = storage.install(scaffold("demo"))
    backup = storage._backup

    def change(parent, bundle):
        result = backup(parent, bundle)
        (root / "extra.txt").write_bytes(b"new")
        return result

    monkeypatch.setattr(storage, "_backup", change)
    with pytest.raises(BundleError, match="changed"):
        storage.remove("demo")
    assert (root / "extra.txt").read_bytes() == b"new"
    assert (root / "SKILL.md").is_file()


def test_removal_requires_a_verified_backup(
    profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = storage.install(scaffold("demo"))
    (root / ".git").mkdir()
    with pytest.raises(BundleError, match="ignored"):
        storage.remove("demo")
    (root / ".git").rmdir()
    original = storage._write
    monkeypatch.setattr(storage, "_write", lambda path, data: original(path, b"lost"))
    with pytest.raises(BundleError):
        storage.remove("demo")
    assert (root / "SKILL.md").is_file()


def test_reject_redirected_sources_and_install_roots(
    profile: Path, tmp_path: Path
) -> None:
    source = _source(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _link(source / "alias", outside)
    with pytest.raises(BundleError):
        local_bundle(source)
    profile.mkdir()
    _link(profile / "skills", outside)
    with pytest.raises(PermissionError):
        storage.install(scaffold("demo"))
    assert not list(outside.iterdir())


def test_hardlinks_and_protected_resources_fail_closed(tmp_path: Path) -> None:
    source = _source(tmp_path)
    (source / ".ENV").write_text("private")
    with pytest.raises(BundleError):
        local_bundle(source)
    (source / ".ENV").unlink()
    (source / "alias").hardlink_to(source / "SKILL.md")
    with pytest.raises(BundleError):
        local_bundle(source)


@pytest.mark.parametrize(
    "bad",
    [
        "../other",
        "a/../../b",
        "a//b",
        "C:/test",
        "/root",
        "name:alternate",
        "CON.txt",
        "aux",
        "AUX.md",
        "file.",
        "trail ",
        "sub\\path",
        "a/\u202ecmd",
        ".env",
        "private.key",
        "nested/skill.md",
        ".Git/HEAD",
        "scripts/\x1b[1m",
    ],
)
def test_archive_paths_are_validated_before_publication(bad: str) -> None:
    # ZipFile.writestr normalizes backslashes when the test runs on Windows.
    data = _zip({"SKILL.md": _MANIFEST, bad: b"resource"})
    if bad == "sub\\path":
        data = data.replace(b"sub/path", b"sub\\path")
    with pytest.raises(BundleError):
        archive_bundle(data)


@pytest.mark.parametrize(
    "names",
    [
        ("a", "a/b"),
        ("a/b", "a"),
        ("A/file", "a/other"),
        ("FILE", "file"),
        ("e\u0301", "\u00e9"),
    ],
)
def test_archive_rejects_ambiguous_destinations(names: tuple[str, str]) -> None:
    with pytest.raises(BundleError):
        archive_bundle(_zip({"SKILL.md": _MANIFEST, names[0]: b"1", names[1]: b"2"}))


@pytest.mark.parametrize("mode", ["w", "w:gz"])
@pytest.mark.parametrize("prefix", ["wrapped", "."])
def test_tar_reads_a_single_static_tree(mode: str, prefix: str) -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode=mode) as archive:
        directory = tarfile.TarInfo(prefix)
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        item = tarfile.TarInfo(f"{prefix}/SKILL.md")
        item.size = len(_MANIFEST)
        archive.addfile(item, io.BytesIO(_MANIFEST))
    assert archive_bundle(data.getvalue()).files == (("SKILL.md", _MANIFEST),)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_tar_link_or_special_member_is_refused(kind: bytes) -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        item = tarfile.TarInfo("SKILL.md")
        item.type = kind
        item.linkname = "../other"
        archive.addfile(item)
    with pytest.raises(BundleError, match="TAR member"):
        archive_bundle(data.getvalue())


def test_zip_link_and_oversized_members_rejected() -> None:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        item = zipfile.ZipInfo("alias")
        item.external_attr = (stat.S_IFLNK | 0o755) << 16
        archive.writestr(item, b"target")
        archive.writestr("SKILL.md", _MANIFEST)
    with pytest.raises(BundleError, match="ZIP member"):
        archive_bundle(data.getvalue())
    with pytest.raises(BundleError, match="ZIP member"):
        archive_bundle(_zip({"SKILL.md": _MANIFEST, "big": b"0" * (2**21 + 1)}))
    with pytest.raises(BundleError, match="Too many"):
        archive_bundle(
            _zip({"SKILL.md": _MANIFEST, **{str(n): b"" for n in range(513)}})
        )


def _transport(
    monkeypatch: pytest.MonkeyPatch,
    data: bytes,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> list[str]:
    calls: list[str] = []
    real = httpx.Client

    def route(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.method == "GET"
        assert request.headers["accept-encoding"] == "identity"
        assert not {"authorization", "cookie", "proxy-authorization"}.intersection(
            request.headers
        )
        return httpx.Response(status, headers=headers, content=data)

    def make(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real(**kwargs, transport=httpx.MockTransport(route))

    monkeypatch.setattr(remote.httpx, "Client", make)
    return calls


def test_remote_before_network_requires_explicit_interactive_review(
    monkeypatch: pytest.MonkeyPatch, profile: Path
) -> None:
    calls = _transport(monkeypatch, b"unused")
    monkeypatch.setattr(skill_packages, "_terminal", lambda: False)
    assert main(["skill", "install", _REMOTE, "--preview"]) == 1
    assert main(["skill", "install", _REMOTE, "--sha256", "1" * 64]) == 1
    monkeypatch.setattr(skill_packages, "_terminal", lambda: True)
    assert main(["skill", "install", _REMOTE]) == 1
    assert main(["skill", "install", _REMOTE, "--sha256", "short"]) == 1
    assert not calls and not profile.exists()


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/example/skills",
        "https://github.com.example.invalid/o/r",
        "https://user@github.com/o/r",
        "https://github.com:443/o/r",
        "https://github.com/o/r?token=abc",
        "https://github.com/o/r#name",
        "https://github.com/o/%2F",
        "https://github.com/o/r/../path",
        "https://127.0.0.1/skills",
        "file:///tmp/test",
    ],
)
def test_remote_rejects_unapproved_urls_before_fetch(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    calls = _transport(monkeypatch, b"unused")
    monkeypatch.setattr(skill_packages, "_terminal", lambda: True)
    assert main(["skill", "install", url, "--preview"]) == 1
    assert not calls


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (302, {"Location": "https://example.invalid/elsewhere"}),
        (200, {"Content-Length": "999999999"}),
        (200, {"Content-Encoding": "br-unsupported"}),
        (401, {}),
    ],
)
def test_fail_closed_offline_remote_responses(
    monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str]
) -> None:
    calls = _transport(
        monkeypatch, _zip({"SKILL.md": _MANIFEST}), status=status, headers=headers
    )
    monkeypatch.setattr(skill_packages, "_terminal", lambda: True)
    assert main(["skill", "install", _REMOTE, "--preview"]) == 1
    assert calls == ["https://codeload.github.com/example/skills/zip/HEAD"]


def test_pin_required_before_read_or_approval(
    profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _zip({"SKILL.md": _MANIFEST})
    calls = _transport(monkeypatch, archive)
    monkeypatch.setattr(skill_packages, "_terminal", lambda: True)
    confirm = Mock(side_effect=AssertionError("approval before checksum"))
    parse = Mock(side_effect=AssertionError("parsed changed source"))
    monkeypatch.setattr(skill_packages, "_confirm", confirm)
    monkeypatch.setattr(remote, "archive_bundle", parse)
    assert main(["skill", "install", _REMOTE, "--sha256", "1" * 64]) == 1
    confirm.assert_not_called()
    parse.assert_not_called()
    assert len(calls) == 1 and not profile.exists()


def test_review_pinned_subdirectory_and_confirm_owner(
    monkeypatch: pytest.MonkeyPatch, profile: Path, capsys: pytest.CaptureFixture
) -> None:
    archive = _zip(
        {
            "skills-main/reference/README.md": b"ignored",
            "skills-main/packages/demo/SKILL.md": _MANIFEST,
            "skills-main/packages/demo/scripts/run.py": _SCRIPT,
        }
    )
    digest = hashlib.sha256(archive).hexdigest()
    calls = _transport(monkeypatch, archive)
    monkeypatch.setattr(skill_packages, "_terminal", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\nexample/skills\n"))
    args = [
        "skill",
        "install",
        _REMOTE + ".git",
        "--ref",
        "main",
        "--subdir",
        "packages/demo",
    ]
    assert main([*args, "--preview"]) == 0
    output = capsys.readouterr().err
    assert digest in output and "script_network" in output and "README" not in output
    assert not profile.exists()
    assert main([*args, "--sha256", digest]) == 1
    assert not profile.exists()
    assert main([*args, "--sha256", digest]) == 0
    assert (profile / "skills" / "demo" / "SKILL.md").read_bytes() == _MANIFEST
    assert not list(profile.rglob("README.md"))
    assert calls == ["https://codeload.github.com/example/skills/zip/main"] * 3


def test_cached_activation_cannot_survive_removal_or_replacement(profile: Path) -> None:
    storage.install(scaffold("demo", "Old"))
    manager = SkillManager({})
    manager.activate("demo", session_id="a")
    manager.activate("demo", session_id="b")
    storage.remove("demo")
    assert manager.active_names("a") == []
    assert not manager.is_active("demo", session_id="b")
    assert not any(item.name == "demo" for item in manager.catalog())
    assert manager.activate("demo")["status"] == "not_found"
    target = storage.install(scaffold("demo", "New"))
    manager.refresh()
    assert manager.activate("demo", session_id="a")["status"] == "activated"
    (target / "SKILL.md").write_bytes(_MANIFEST)
    assert manager.activate("demo", session_id="a")["status"] == "not_found"
    manager.refresh()
    assert not manager.active_names("a")
    assert manager.get("demo").description == "Sample workflow"


def test_untrusted_manifest_metadata_has_a_depth_bound() -> None:
    nested = b"[" * 1000 + b"0" + b"]" * 1000
    manifest = _MANIFEST.replace(b"name:", b"extra: " + nested + b"\nname:")
    with pytest.raises(BundleError, match="frontmatter"):
        archive_bundle(_zip({"SKILL.md": manifest}))
