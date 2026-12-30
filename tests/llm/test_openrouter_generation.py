"""Bound post-stream billing lookups without replaying a model request."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from penguin.llm import openrouter_generation as receipts

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_BASE = "https://fixture.invalid/api/v1/"
_HEADERS = {
    "Authorization": "Bearer private-key",
    "HTTP-Referer": "https://fixture.invalid/",
    "X-Title": "Penguin",
    "X-Private": "never forward this",
}


async def _recover(client: httpx.AsyncClient) -> dict[str, Any]:
    return await receipts.recover_usage(
        client, base_url=_BASE, headers=_HEADERS, generation_id="gen-test"
    )


def test_generation_identity_prefers_openrouter_and_skips_non_generation_ids() -> None:
    headers = {"GENERATION-ID": "other", "x-openrouter-generation-id": "gen-test"}
    assert receipts.generation_id_from_headers(headers) == "gen-test"
    assert receipts.generation_id_from_headers(None) is None
    assert receipts.generation_id_from_chunk({"id": "chatcmpl-other"}) is None
    assert (
        receipts.generation_id_from_chunk(
            {"id": "chatcmpl-other", "metadata": {"generation_id": "gen-test"}}
        )
        == "gen-test"
    )


@pytest.mark.parametrize("raw", [None, "", "gen-?extra", "gen-\nkey", "x" * 257])
@pytest.mark.asyncio
async def test_missing_authority_or_invalid_id_never_contacts_a_server(
    raw: str | None,
) -> None:
    contacted = []

    def reject(request: httpx.Request) -> httpx.Response:
        contacted.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
        for headers, generation in ((_HEADERS, raw), ({}, "gen-test")):
            assert not await receipts.recover_usage(
                client, base_url=_BASE, headers=headers, generation_id=generation
            )
    assert not contacted


@pytest.mark.asyncio
async def test_late_receipt_uses_only_same_origin_and_billing_headers() -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "gen-test",
                    "native_tokens_prompt": "23",
                    "native_tokens_completion": 4,
                    "native_tokens_cached": "11",
                    "native_tokens_reasoning": 2,
                    "total_cost": "0.00012",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await _recover(client) == {
            "prompt_tokens": 23,
            "completion_tokens": 4,
            "reasoning_tokens": 2,
            "total_tokens": 27,
            "input_cache_read_tokens": 11,
            "input_cache_write_tokens": 0,
            "cost": 0.00012,
        }
    assert len(requests) == 2
    for request in requests:
        assert request.method == "GET"
        assert str(request.url) == f"{_BASE}generation?id=gen-test"
        assert request.headers["authorization"] == _HEADERS["Authorization"]
        assert request.headers["http-referer"] == _HEADERS["HTTP-Referer"]
        assert request.headers["x-title"] == "Penguin"
        assert "x-private" not in request.headers


@pytest.mark.parametrize(
    "kind", ["mismatch", "redirect", "corrupt", "nonfinite", "transport"]
)
@pytest.mark.asyncio
async def test_bad_receipt_is_a_bounded_miss(
    kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if kind == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.invalid/"})
        if kind == "transport":
            raise httpx.ReadError("private-key")
        if kind == "corrupt":
            return httpx.Response(200, content=b"private-key")
        if kind == "nonfinite":
            return httpx.Response(200, content=b'{"data":{"usage":1e309}}')
        return httpx.Response(200, json={"data": {"id": "other", "tokens_prompt": 9}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        with caplog.at_level(logging.DEBUG):
            assert not await _recover(client)
    assert len(requests) == 2
    assert {r.url.host for r in requests} == {"fixture.invalid"}
    assert "private-key" not in caplog.text
    for record in caplog.records:
        if record.name == receipts.__name__:
            assert "gen-test" not in record.getMessage()
            assert record.exc_info is None


class _SlowBody(httpx.AsyncByteStream):
    def __init__(self, oversized: bool) -> None:
        self.oversized = oversized
        self.closed = False
        self.started = asyncio.Event()
        self.consumed_after_limit = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.started.set()
        if self.oversized:
            yield b" " * (receipts._MAX_RECEIPT_BYTES + 1)
            self.consumed_after_limit = True
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("oversized", [False, True])
@pytest.mark.asyncio
async def test_receipt_deadline_and_size_limit_close_the_stream(
    oversized: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    streams = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = _SlowBody(oversized)
        streams.append(body)
        return httpx.Response(200, stream=body)

    monkeypatch.setattr(receipts, "_LOOKUP_TIMEOUT_SECONDS", 0.05)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert not await asyncio.wait_for(_recover(client), timeout=3)
    assert len(streams) == 2
    assert all(s.closed and not s.consumed_after_limit for s in streams)


@pytest.mark.asyncio
async def test_cancelled_lookup_does_not_retry() -> None:
    stream = _SlowBody(False)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = asyncio.create_task(_recover(client))
        await asyncio.wait_for(stream.started.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stream.closed
    assert len(requests) == 1
