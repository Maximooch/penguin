# Web Security Follow-Up Bugs

Date: 2026-04-18
Branch: `refactor-web-security-overhaul`

## Verified Bugs

### Fixed high risk
- Startup-token auth is now scoped to loopback peers in `penguin/web/middleware/auth.py`.
- Auth-failure suppression is now bounded and path-normalized in `penguin/web/middleware/auth.py`.
- `PORT` parsing in `penguin/web/server.py` now fails with a controlled startup error path.
- Local auth token cache writes in `penguin/web/server.py` are now non-fatal.

### Verified web follow-ups
- The browser removes the startup token from the address bar before authentication.
- `POST /api/v1/auth/session` accepts one uncompressed JSON object of up to 4 KiB with a `token` field. A successful exchange sets an HttpOnly cookie. Use loopback or HTTPS. Browser origins must match the request scheme, host and port for both sign-in and sign-out.
- `POST /api/v1/auth/logout` clears the configured cookie. The browser endpoints and authenticated specification preview have no dependency on provider startup.
- The loopback cache is shared by the launcher and server. The server publishes a private file by atomic replacement. The launcher ignores missing, malformed or redirected files. Use a user-owned directory under `PENGUIN_LOCAL_AUTH_CACHE_DIR` when overriding the default. On POSIX the file must be private and the cache directory must deny writes from other users. Avoid symlinks, Windows junctions and other reparse points in the cache path.
- Dashboard teardown clears reconnect timers. The chat UI restores unsent drafts on authorization failure and renders only safe Markdown elements. Legacy launch scripts delegate to the canonical web entry point.
- The project serializer accepts adapters without a phase and returns JSON null. Authentication route handling and serialization live in dedicated modules.
- Browser auth fixtures restore process state and keep credential stores inside isolated test profiles.

### TUI follow-ups held for the frontend track
- TUI prompt send path in `penguin-tui/packages/opencode/src/cli/cmd/tui/component/prompt/index.tsx` only clears pending state on network exceptions, not non-2xx responses.
- TUI bootstrap fetches in `penguin-tui/packages/opencode/src/cli/cmd/tui/context/sync.tsx` still swallow non-OK protected bootstrap responses.

## Verification

Run `uv run pytest -q tests/test_local_auth.py tests/api/test_browser_sessions.py tests/api/test_websocket_tickets.py tests/api/test_static_socket_lifecycle.py tests/api/test_web_auth_hardening.py` in an isolated profile. The browser script tests need Node.js. No provider credentials are required.


## One-use browser socket tickets

Sign in on the same origin over HTTPS or a loopback address. Send an authenticated
`POST /api/v1/auth/ws-ticket` with JSON `{"path":"/api/v1/chat/stream"}`. The same
API accepts `/api/v1/tasks/stream`, `/api/v1/events/ws`, `/api/v1/ws/messages` and
`/api/v1/ws/telemetry`. Supply only the exact path when minting. A telemetry
interval or event filter can be set separately on the socket URL.

The response contains `ticket`, `protocol` and `expires_in` in seconds. Offer
`[protocol, "penguin.ticket." + ticket]` as the second argument to
`new WebSocket(url, protocols)`. The server selects only `penguin.ws.v1`. A
ticket is valid for one attempt, up to 30 seconds, and expires with the source
credential if sooner. Fetch another before retrying. Do not put a ticket or API
key in the URL, protocol logs, telemetry, saved settings or browser storage.
Have reverse proxies preserve the complete subprotocol offer, redact this header
from logs, forward only trusted scheme/host details and enforce TLS externally.

Existing header clients and same-origin browser cookie clients still work.
A failed ticket never falls back to ambient cookies. On servers with web auth
explicitly disabled the ticket endpoint returns HTTP 401 with
`X-Penguin-Auth: disabled`. Only this explicit signal permits a browser client
to open an uncredentialed socket. Anonymous users and the Link service cannot
mint tickets.

Workers on one host share bounded, one-time receipts in the user's private
configuration directory. The store holds the ticket hash and a signed grant.
It contains no API key, startup token, JWT, session cookie or unredacted user
claims. The issuing and redeeming workers must use the same profile and
credential configuration. For cookie clients, set the same private
`PENGUIN_SESSION_SECRET` on every worker or keep each browser on one process.
For deployments on separate hosts, route issuance and upgrade to the same
host. Storage failure denies admission.

### Manual verification

1. Use an isolated profile and an unused loopback port. Sign in through
   `/authorize` and inspect the Network panel for a 200 response to the ticket
   POST followed by a 101 upgrade without credentials in the request URL.
2. Verify that the selected subprotocol contains only `penguin.ws.v1`. Close
   the connection and reconnect. Each upgrade needs a fresh ticket.
3. Check `tests/api/test_websocket_tickets.py` for replay, expiry, cross-origin,
   credential rotation, malformed offer and concurrent worker cases. The
   loopback test in `tests/api/test_task_stream_execution.py` uses a fake engine
   and verifies that a ticket-launched task can be resumed under the same HTTP
   credential while another caller receives only public status.
