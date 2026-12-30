"""The CLI and backend share a private, atomic local bootstrap token cache."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from penguin import auth_storage
from penguin.auth_storage import check_auth_file
from penguin.local_auth import (
    local_auth_token_path,
    read_local_auth_token,
    write_local_auth_token,
)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "penguin" / "auth"
    monkeypatch.setenv("PENGUIN_LOCAL_AUTH_CACHE_DIR", str(directory))
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "9000")
    return directory


def test_cache_file_is_private_and_replacement_is_atomic(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert read_local_auth_token() is None
    assert not cache.exists()
    path = write_local_auth_token("original")
    assert path == cache / "127.0.0.1-9000.token"
    assert read_local_auth_token("http://localhost:9000") == "original"
    assert read_local_auth_token("http://[::1]:9000") == "original"
    assert read_local_auth_token(port=9001) is None
    check_auth_file(path.lstat())

    def fail(name: str, target: Path) -> None:
        assert Path(name).parent == cache
        check_auth_file(Path(name).lstat())
        assert path == target
        assert read_local_auth_token() == "original"
        raise OSError("publish failed")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="publish failed"):
        write_local_auth_token("replacement")
    assert read_local_auth_token() == "original"
    assert list(cache.iterdir()) == [path]


@pytest.mark.parametrize("host", ["../../outside", r"..\outside", "bad/name", "a\nb"])
def test_host_cannot_select_another_path(cache: Path, host: str) -> None:
    assert read_local_auth_token(host=host) is None
    with pytest.raises(ValueError):
        write_local_auth_token("token", host=host)
    assert not cache.exists()


@pytest.mark.parametrize("token", [" ", "x" * 4097, "a\nb", "é", "a\0b"])
def test_invalid_tokens_are_not_loaded(cache: Path, token: str) -> None:
    with pytest.raises(ValueError):
        write_local_auth_token(token)
    path = write_local_auth_token("valid")
    path.write_bytes(token.encode())
    assert read_local_auth_token() is None


@pytest.mark.parametrize("parent", [True, False])
def test_directory_links_are_rejected_before_creation(
    cache: Path, tmp_path: Path, parent: bool
) -> None:
    remote = tmp_path / "outside"
    remote.mkdir()
    link = cache.parent if parent else cache
    link.parent.mkdir(exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(remote), str(link))
    else:
        link.symlink_to(remote, target_is_directory=True)
    assert read_local_auth_token() is None
    with pytest.raises(PermissionError):
        write_local_auth_token("sensitive")
    assert list(remote.iterdir()) == []


@pytest.mark.parametrize("kind", ["hard", "symbolic"])
def test_linked_token_is_never_read_or_updated(
    cache: Path, tmp_path: Path, kind: str
) -> None:
    cache.mkdir(mode=0o700, parents=True)
    target = tmp_path / "outside"
    target.write_bytes(b"preserve")
    target.chmod(0o600)
    path = local_auth_token_path()
    if kind == "symbolic":
        try:
            path.symlink_to(target)
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                pytest.skip("Windows symbolic link privilege unavailable")
            raise
    else:
        path.hardlink_to(target)
    assert read_local_auth_token() is None
    with pytest.raises(PermissionError):
        write_local_auth_token("sensitive")
    assert target.read_bytes() == b"preserve"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file and directory permissions")
@pytest.mark.parametrize("bad", ["file", "directory"])
def test_untrusted_permissions_fail_closed(cache: Path, bad: str) -> None:
    path = write_local_auth_token("original")
    if bad == "file":
        path.chmod(0o644)
    else:
        cache.chmod(0o777)
    assert read_local_auth_token() is None
    with pytest.raises(PermissionError):
        write_local_auth_token("replacement")
    assert path.read_text() == "original"


@pytest.mark.parametrize("uid,mode", [(0, 0o777), (1001, 0o755), (1001, 0o1777)])
def test_rejects_unsafe_posix_ancestors_even_on_other_platforms(
    monkeypatch: pytest.MonkeyPatch, uid: int, mode: int
) -> None:
    monkeypatch.setattr(
        auth_storage, "os", SimpleNamespace(name="posix", getuid=lambda: 1000)
    )
    parent = SimpleNamespace(
        lstat=lambda: SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | mode)
    )
    directory = SimpleNamespace(
        is_absolute=lambda: True, parts=("cache",), parents=(parent,)
    )
    with pytest.raises(PermissionError):
        auth_storage.auth_directory(directory, create=False)
