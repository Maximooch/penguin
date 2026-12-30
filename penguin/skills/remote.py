"""Fetch a bounded GitHub source snapshot, with no credentials or VCS hooks."""

from __future__ import annotations

import hashlib
import hmac
import re
import time

import httpx

from penguin.skills.bundle import MAX_ARCHIVE, Bundle, BundleError, archive_bundle

__all__ = ["fetch_github", "verify_digest"]


def verify_digest(digest: str, expected: str) -> None:
    """Bind approval to the exact archive or local snapshot bytes."""
    if not re.fullmatch("[0-9a-fA-F]{64}", expected):
        raise BundleError("Supply a 64-character SHA-256 digest")
    if not hmac.compare_digest(digest, expected.lower()):
        raise BundleError("SHA-256 mismatch. Review the changed source.")


def _repository(url: str, ref: str) -> str:
    match = re.fullmatch(
        r"https://github\.com/([a-zA-Z0-9][a-zA-Z0-9-]{0,38})/"
        r"([a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,103})/?",
        url,
    )
    if match is None:
        raise BundleError("Expected an HTTPS GitHub owner/repository URL")
    owner, name = match.groups()
    name = name.removesuffix(".git")
    if (
        not name
        or name.endswith(".")
        or owner.endswith("-")
        or len(ref) > 128
        or not all(
            re.fullmatch("[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", part)
            for part in ref.split("/")
        )
    ):
        raise BundleError("Invalid GitHub owner, repository or revision")
    return f"{owner}/{name}"


def _download(url: str) -> bytes:
    started = time.monotonic()
    try:
        with (
            httpx.Client(
                follow_redirects=False, timeout=15.0, trust_env=False
            ) as client,
            client.stream(
                "GET", url, headers={"Accept-Encoding": "identity"}
            ) as response,
        ):
            if response.status_code != 200 or (
                response.headers.get("Content-Encoding", "identity").lower()
                != "identity"
            ):
                raise BundleError("Expected an unredirected GitHub archive")
            length = response.headers.get("Content-Length")
            if length is not None and (
                not length.isdecimal() or len(length) > 10 or int(length) > MAX_ARCHIVE
            ):
                raise BundleError("Invalid or oversized GitHub archive length")
            data = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() - started > 45:
                    raise BundleError("GitHub archive download timed out")
                if len(data) + len(chunk) > MAX_ARCHIVE:
                    raise BundleError("GitHub archive exceeds the size limit")
                data.extend(chunk)
            return bytes(data)
    except httpx.HTTPError as exc:
        raise BundleError("GitHub source archive unavailable") from exc


def fetch_github(
    url: str, *, ref: str, subdir: str | None, expected: str | None
) -> tuple[str, Bundle]:
    """Pin the host and verify bytes before parsing any reviewed archive."""
    repository = _repository(url, ref)
    if expected is not None and not re.fullmatch("[0-9a-fA-F]{64}", expected):
        raise BundleError("Supply a 64-character SHA-256 digest")
    data = _download(f"https://codeload.github.com/{repository}/zip/{ref}")
    if expected is not None:
        verify_digest(hashlib.sha256(data).hexdigest(), expected)
    if not data.startswith(b"PK"):
        raise BundleError("Expected a GitHub ZIP archive")
    return repository, archive_bundle(data, subdir=subdir)
