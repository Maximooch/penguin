"""Check an OpenRouter configuration locally or run explicit synthetic probes."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from typing import Any

import httpx

from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.contracts import LLMProviderError
from penguin.llm.diagnostics import get_debugger
from penguin.llm.model_config import ModelConfig

__all__ = ["main"]

_PROMPT = [{"role": "user", "content": "Reply with the single word ready."}]
_REPLAY = [
    {"role": "user", "content": "What did the synthetic check report?"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "type": "function",
                "id": "call_synthetic",
                "function": {"name": "check", "arguments": "{}"},
            }
        ],
    },
    {"role": "tool", "tool_call_id": "call_synthetic", "content": "ready"},
]
_PROBES = {
    "basic": (_PROMPT, False),
    "streaming": (_PROMPT, True),
    "tools": (_REPLAY, False),
    "conversation": (
        [*_REPLAY, {"role": "user", "content": "Repeat that word."}],
        True,
    ),
}


async def _probe(
    gateway: OpenRouterGateway, name: str, *, verbose: bool
) -> dict[str, Any]:
    messages, stream = _PROBES[name]
    count = 0

    async def received(_text: str, kind: str) -> None:
        nonlocal count
        if kind == "assistant":
            count += 1

    try:
        text = await gateway.get_response(
            messages=messages,
            max_output_tokens=64,
            stream=stream,
            stream_callback=received if stream else None,
        )
    except LLMProviderError as exc:
        return {"passed": False, "error": exc.error.category.value}
    result = {"passed": bool(text.strip()) and (not stream or count > 0)}
    if verbose:
        result.update(
            chunks=count, finish_reason=gateway.get_last_finish_reason().value
        )
    return result


async def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Report metadata only. Network access requires an explicit probe and --live."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.getenv("PENGUIN_MODEL"))
    parser.add_argument(
        "--verbose", action="store_true", help="Show chunk counts and finish reasons"
    )
    parser.add_argument(
        "--live", action="store_true", help="Allow billed OpenRouter requests"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate-config", action="store_true")
    mode.add_argument("--run-full-test", action="store_true")
    mode.add_argument("--test-streaming", action="store_true")
    mode.add_argument("--test-tools", action="store_true")
    args = parser.parse_args(argv)
    probes = (
        tuple(_PROBES)
        if args.run_full_test
        else ("streaming",)
        if args.test_streaming
        else ("tools",)
        if args.test_tools
        else ()
    )
    if probes and not args.live:
        parser.error("Model probes require --live and may incur provider charges.")
    key = os.getenv("OPENROUTER_API_KEY")
    checks = await get_debugger().validate_openrouter_config(
        {"model": args.model, "api_key": key}
    )
    if not probes or checks["errors"]:
        print(json.dumps(checks))
        return int(bool(checks["errors"]))

    config = ModelConfig(
        model=args.model,
        provider="openrouter",
        client_preference="openrouter",
        api_key=key,
        max_output_tokens=64,
    )
    results = {}
    # Avoid wire-level SDK logging during the explicit probe.
    sdk_logger = logging.getLogger("openai")
    previous_level = sdk_logger.level
    sdk_logger.setLevel(logging.WARNING)
    try:
        async with httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False
        ) as http:
            gateway = OpenRouterGateway(
                config, base_url="https://openrouter.ai/api/v1", http_client=http
            )
            for name in probes:
                results[name] = await _probe(gateway, name, verbose=args.verbose)
    except (ValueError, httpx.HTTPError):
        print(json.dumps({"error": "Unable to initialize the OpenRouter probe"}))
        return 1
    finally:
        sdk_logger.setLevel(previous_level)
    print(json.dumps(results))
    return int(any(not report["passed"] for report in results.values()))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
