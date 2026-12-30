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

Run `uv run pytest -q tests/test_local_auth.py tests/api/test_browser_sessions.py tests/api/test_browser_status.py tests/api/test_web_auth_hardening.py` in an isolated profile. The browser script tests need Node.js. No provider credentials are required.
