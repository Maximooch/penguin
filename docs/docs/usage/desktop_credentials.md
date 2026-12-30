# Desktop provider credentials

Choose this option on a personal computer with an unlocked OS credential
store. For a server or shared account, inject secrets from the service
manager and keep the desktop integration disabled.

## Enable the vault

Install the `keyring` extra and set `PENGUIN_AUTH_CREDENTIAL_BACKEND=keyring`
in the launching **process**. Repeat this for each program that should use
the same credentials, including a separately started `penguin-web`.
Automatically loaded `.env` files cannot select a backend.

```bash
export PENGUIN_AUTH_CREDENTIAL_BACKEND=keyring
uv run --extra keyring penguin
```

```powershell
$env:PENGUIN_AUTH_CREDENTIAL_BACKEND = "keyring"
uv run --extra keyring penguin
```

The examples run from a source checkout. For a packaged installation,
install `penguin-ai[keyring]` and run `penguin` with the same environment.
Use setup or the provider connection interface to save a credential.
Penguin uses the system [keyring](https://keyring.readthedocs.io/en/latest/)
backend for Windows Credential Manager, macOS Keychain or Linux Secret
Service. Linux needs a working session bus and unlocked Secret Service.
Penguin selects the native implementation directly.

## Understand what changes

- The default `file` backend keeps existing JSON and setup `.env` behavior.
  An unknown backend is an error. A vault failure never writes a substitute
  plaintext provider file.
- Switching backends does not copy, delete or rewrite old credentials.
  Reconnect, verify the provider, then remove previous plaintext copies
  yourself if safe. Check process variables and existing `.env` files as
  well. Environment API keys still take precedence, with the existing
  exception for saved OpenAI OAuth and an environment API key.
- The wizard writes new provider keys directly to the vault. Direct clients
  can use a saved key for a built-in native provider or OpenRouter with no
  custom base URL. Endpoint-bound local credentials retain their own
  endpoint checks. Link authorization is independent.
- This protects stored data. The running backend can load credentials into
  process memory and, for some providers, into the process environment.
  Restrict tools, child processes and access to the desktop account.
  Restart running services after switching accounts or storage.

## Recovery and removal

The desktop entry holds a short key for an absolute file location and
purpose. A sibling `credentials.json.vault` contains the
[Fernet-encrypted record](https://cryptography.io/en/latest/fernet/).
The default parent is `$HOME/.config/penguin/providers`. An operator can
provide an absolute `PENGUIN_PROVIDER_CREDENTIALS_STORE` path, to which
Penguin appends `.vault`. The encrypted file is limited to 4 MiB. A
`.lock` sibling serializes updates across local processes.

Disconnect a provider from the same profile. Removing the last saved
provider removes that vault and its native key. This does not revoke tokens
at the provider or remove credentials from other backends. Rotate exposed
keys through the provider.

If access fails, check the extra, OS account, unlocked store, path and file
permissions. Do not move or replace the encrypted file during recovery.
Losing the matching desktop entry prevents decryption. Preserve the old
file while investigating. To start fresh with a new vault, choose a new
absolute store path and sign in again.
