"""Configure a user-owned endpoint from the backend host."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json

from penguin.llm.local_endpoint import (
    LOCAL_PROVIDERS,
    local_endpoint,
    save_endpoint,
    select_local_model,
)
from penguin.web.services.local_discovery import discover_local
from penguin.web.services.provider_credentials import (
    remove_provider_credential,
    set_provider_credential,
)

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    """Confirm an inference target, optionally save a token and choose a model."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=sorted(LOCAL_PROVIDERS))
    parser.add_argument(
        "--endpoint", help="Ollama HTTP root or local Chat Completions /v1 base"
    )
    parser.add_argument(
        "--trust-remote",
        action="store_true",
        help="Allow this server to receive prompts and workspace context",
    )
    parser.add_argument(
        "--trust-plaintext",
        action="store_true",
        help="Also allow unencrypted remote HTTP without a token",
    )
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument(
        "--token", action="store_true", help="Prompt privately for a bearer token"
    )
    auth.add_argument(
        "--remove-token", action="store_true", help="Remove only the credential"
    )
    parser.add_argument("--discover", action="store_true", help="List installed models")
    parser.add_argument(
        "--model", help="Select an exact identifier from a fresh discovery"
    )
    args = parser.parse_args(argv)
    provider = args.provider
    try:
        if args.remove_token:
            remove_provider_credential(provider)
            if not (args.discover or args.model or args.endpoint):
                return 0
        endpoint = None if args.endpoint else local_endpoint(provider)
        if endpoint is None or endpoint.source != "config":
            endpoint = save_endpoint(
                provider,
                endpoint.url if endpoint else args.endpoint,
                trust_remote=args.trust_remote,
                trust_plaintext=args.trust_plaintext,
            )
        if args.token:
            if endpoint.mode != "local" and endpoint.url.startswith("http://"):
                parser.error("Use HTTPS before adding a remote server credential.")
            set_provider_credential(
                provider,
                {
                    "type": "api",
                    "endpoint": endpoint.url,
                    "key": getpass.getpass("Bearer token: "),
                },
            )
            endpoint = local_endpoint(provider)
        if args.discover or args.model:
            result = asyncio.run(discover_local(provider, refresh=True))
            if args.model:
                if args.model not in result.models:
                    parser.error(
                        "Run --discover and select an exact model from this server."
                    )
                select_local_model(endpoint, args.model)
            print(
                json.dumps(
                    {**result.payload(args.model or ""), "models": list(result.models)}
                )
            )
            return 0 if result.connected else 1
        print(
            json.dumps(
                {
                    "endpoint": endpoint.url,
                    "mode": endpoint.mode,
                    "warnings": endpoint.warnings,
                }
            )
        )
        return 0
    except ValueError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("Could not update the local server settings.")


if __name__ == "__main__":
    raise SystemExit(main())
