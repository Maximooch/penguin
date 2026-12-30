# Run-scoped Link inference

An isolated Penguin runtime can use `LINK_INFERENCE_RUNTIME_TOKEN` for Link inference.
Link issues this credential for one run and enforces its workspace, model, permissions, and lifetime.
Penguin sends it as an `Authorization: Bearer` header.
It does not send service-authentication headers in this mode.

For an isolated runtime:

1. Set `LINK_INFERENCE_BASE_URL` to the trusted Link broker URL.
2. Set `LINK_INFERENCE_RUNTIME_TOKEN` to the run credential from the trusted launcher.
3. Leave `LINK_INFERENCE_SERVICE_TOKEN` and `LINK_INTERNAL_SERVICE_SECRET` unset.
4. Keep provider keys and Link service secrets outside the runtime.
5. Set `LINK_INFERENCE_PROTOCOL=chat_completions` for Link's scoped broker.

Malformed or mixed credentials cause a configuration error.
Penguin does not fall back to broader credentials after an authorization failure.
Request previews and configuration representations exclude both credential types.
The existing service-token configuration remains available for trusted servers.

This change does not provide container isolation or credential renewal.
The Link control plane owns those operations.

## Broker restart recovery

Standalone run-token Chat Completions calls can reconnect twice, with
backoff, when dispatch demonstrably never started or the broker explicitly
rejected it before generation. An Engine-managed invocation uses its
existing retry budget. The two loops do not multiply attempts. A retry
receives a new request ID and keeps completed tool results in context.

Penguin buffers run-token attempts until a terminal response. Cancellation
interrupts the call or backoff. A write timeout, read timeout, disconnect
after headers, partial content or an ambiguous charge stops the invocation.
Penguin cannot resume a lost generation or reconcile a pending Link charge
by resubmitting it.

## Optional server-authorized OpenRouter handoff

**Disabled by default.** Penguin ships the integration contract and fake
tests. It ships no Link implementation that grants or settles a handoff.
An existing runtime token, request flag, project setting, environment variable
or ordinary OpenRouter key cannot opt a session into this behavior.

A trusted Link service can explicitly construct `LinkProviderConfig` with
`protocol="chat_completions"`, a service credential and
`openrouter_fallback=OpenRouterFallback(authority)`. The contract lives in
`penguin.llm.providers.link.fallback`. This is a server integration point.
Runtime-token and Responses configurations reject it.

A handoff is eligible only for a connection error or connection timeout
before broker response headers. HTTP failures, pool saturation, writes,
reads, in-band errors and failures after any output or tools cannot trigger
it. The original Link invocation and its scheduler reservation remain active.

The Link service must implement both operations before deployment.

1. `reserve(intent)` must atomically exclude prior or concurrent broker
   acceptance, verify the workspace, user, run, session, agent, model and
   spend limit, and authorize sending this exact request to OpenRouter.
   The intent includes the original and outgoing payload hashes, output
   ceiling and fixed destination. Return a matching, unexpired
   `FallbackGrant` with a dedicated Link-funded
   [OpenRouter API key](https://openrouter.ai/docs/api/reference/authentication).
   Link must limit that credential to this reservation and revoke it after
   use. A repeated reservation cannot authorize a second submission.
2. `settle(intent, receipt)` must durably verify the OpenRouter response ID
   and token counts against that reservation, debit Link credits at most
   once and confirm success with `True`. A missing receipt leaves the
   reservation pending for Link reconciliation. Link must also recover
   reservations when the process exits before settlement, a grant expires
   or an authority call times out.

Penguin uses a fresh HTTPS client for one buffered completion. It strips
local message metadata and sends no Link headers, cookies, operator keys,
ambient proxies or redirects. Streaming callers receive buffered output
after settlement. Missing confirmation blocks output and tools. A failed
handoff cannot cause replay through either provider.

## Direct OpenRouter access

The old proxy example using `OPENAI_BASE_URL`, `X-Link-*` headers or
`sk-link-*` keys is superseded. The compatibility client can report legacy
settings, but its generic provider path rejects Link attribution.

For separately billed access, choose `client_preference: openrouter` and
supply your own OpenRouter API key without Link context. An explicit
OpenRouter endpoint remains in effect. OpenAI-specific base URLs cannot
redirect this key. Supply endpoint overrides and Link service configuration
through the trusted launching process. Automatically loaded `.env` files
cannot set `OPENROUTER_BASE_URL`, `PENGUIN_OPENROUTER_BASE_URL`,
`PENGUIN_API_BASE`, `LINK_INFERENCE_*` or `LINK_INTERNAL_*`.
