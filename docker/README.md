# Penguin Docker

## Images
- Web API image (default): serves FastAPI on port 8000.

## Build
```bash
# Local dev (install from repo)
DOCKER_BUILDKIT=1 docker build -t penguin:web-local -f docker/Dockerfile.web --build-arg INSTALL_MODE=local .

# Release build with an explicitly selected published version
DOCKER_BUILDKIT=1 docker build -t penguin:web -f docker/Dockerfile.web --build-arg INSTALL_MODE=release --build-arg PENGUIN_VERSION="$PENGUIN_VERSION" .
```

## Run
```bash
# Web default with OpenRouter (recommended for latest models)
docker run --rm -p 127.0.0.1:8000:8000 \
  --env-file .env \
  -e PENGUIN_DEFAULT_MODEL="deepseek/deepseek-v3.2-exp" \
  -e PENGUIN_DEFAULT_PROVIDER="openrouter" \
  -e PENGUIN_CLIENT_PREFERENCE="openrouter" \
  -e DEBUG="true" \
  penguin:web

# Or with GPT-5 via OpenRouter
docker run --rm -p 127.0.0.1:8000:8000 \
  --env-file .env \
  -e PENGUIN_DEFAULT_MODEL="openai/gpt-5" \
  -e PENGUIN_DEFAULT_PROVIDER="openrouter" \
  -e PENGUIN_CLIENT_PREFERENCE="openrouter" \
  penguin:web

# Or direct OpenAI
docker run --rm -p 127.0.0.1:8000:8000 \
  --env-file .env \
  -e PENGUIN_DEFAULT_MODEL="openai/gpt-4o" \
  -e PENGUIN_DEFAULT_PROVIDER="openai" \
  -e PENGUIN_CLIENT_PREFERENCE="native" \
  penguin:web

# Health
curl -s http://localhost:8000/api/v1/health

# Capabilities (shows current model)
curl -s http://localhost:8000/api/v1/capabilities | jq .
```

## Required env vars (.env file)
```env
# API Key (choose based on provider)
OPENROUTER_API_KEY=sk-or-...  # Recommended for latest models
# Or direct provider keys:
OPENAI_API_KEY=sk-...
ANTHROPIC_API_KEY=sk-ant-...

# Model configuration (matches config.example.yml)
PENGUIN_DEFAULT_MODEL=deepseek/deepseek-v3.2-exp
PENGUIN_DEFAULT_PROVIDER=openrouter
PENGUIN_CLIENT_PREFERENCE=openrouter

# Workspace path (must be writable by penguinuser uid 10001)
PENGUIN_WORKSPACE=/home/penguinuser/penguin_workspace

# Optional: Enable debug logging to see LLM requests
PENGUIN_DEBUG=1
```

## Local GitHub App credentials
- Preferred: operator-managed installation token mounted as GITHUB_TOKEN.
- For App auth:
  - GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID, GITHUB_APP_PRIVATE_KEY_PATH (mount PEM at /secrets/github-app.pem)
  - GITHUB_REPOSITORY (e.g., owner/repo)

## Notes
- Runs as non-root user uid 10001.
- Health endpoint: /api/v1/health.
- The default command is `penguin-web`. The local image installs the checked-out
  package from the locked project. Rebuild after editing the source.
- Image tags: publish immutable :sha and optionally promote to :latest / :vX.Y.Z.

## Container agents

Build the checkout with the tag used by the one-shot worker.

```sh
docker build --file docker/Dockerfile.web --tag penguin-agent:latest .
```

The standard Docker worker has no network, host temporary directory, provider
credentials or mounted project. It makes one text inference request through
the launcher's configured model client. Missing images, unavailable Docker,
unsupported sandbox types and invalid worker responses fail the invocation.
There is no fallback to in-process execution.

A trusted launcher can inject a configured `ContainerExecutor` with a worker
registered in the image under `penguin.container_agents`. Its async handler
receives the prompt, a context restricted to project and task identifiers,
and a path to `/workspace`. It returns a mapping with a status. Install only
reviewed handlers. The image owns the code that runs inside the container.
The launcher must choose the worker and explicitly supply a dedicated checkout
as `workspace_mount`. That directory must be both the active project root and
an allowed root. Writes require `writable=True` on the trusted executor and a
checkout writable by UID 10001. Never mount a credential store, a host home or
a checkout shared with another run. Only use this path with a local Docker daemon.

## Link image

The optional `link` target uses a separately supplied Linux binary from
`docker/vendor/lk`. Provide its trusted SHA-256 and version as build arguments
`LK_SHA256` and `LK_VERSION`. The build checks the checksum before execution.
Use the version string printed by the approved binary. The regular web build
skips this stage. Link retains publication authority and master credentials.
Do not copy a GitHub App key into a worker or include secrets in build arguments.
See [draft publication and recovery](../docs/docs/usage/github_contributions.md).
