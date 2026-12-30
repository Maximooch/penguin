"""Explicit local MCP OAuth sign-in. This command never loads a project layer."""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

import yaml

from penguin.config_mcp import normalize_mcp_settings
from penguin.config_paths import get_user_config_path
from penguin.integrations.mcp.config import MCPServerConfig, load_mcp_server_configs
from penguin.integrations.mcp.oauth_config import OAuthRequired

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

__all__ = ["main"]


def _server(name: str, *, logout: bool) -> MCPServerConfig:
    """Use one complete saved operator entry, with no project or dotenv merge."""
    override = os.environ.get("PENGUIN_CONFIG_PATH")
    path = Path(override).expanduser() if override else get_user_config_path()
    if not path.is_absolute():
        raise OAuthRequired("Use an absolute operator configuration path")
    try:
        settings = normalize_mcp_settings(
            yaml.safe_load(path.read_text(encoding="utf-8"))
        )
        section = settings.get("mcp", {})
        servers = section.get("servers", {})
        matches = [
            (key, data)
            for key, data in servers.items()
            if isinstance(data, dict) and (data.get("name") or key) == name
        ]
        if len(matches) != 1:
            raise OAuthRequired(
                "Choose one OAuth server from the operator configuration"
            )
        key, data = matches[0]
        server = MCPServerConfig.from_mapping(key, data)
        selected = {"mcp": {**section, "servers": {key: data}}}
        if not server.oauth or (not logout and not load_mcp_server_configs(selected)):
            raise OAuthRequired("Choose an enabled OAuth server")
        return server
    except OAuthRequired:
        raise
    except (
        OSError,
        UnicodeError,
        yaml.YAMLError,
        AttributeError,
        TypeError,
        ValueError,
    ):
        raise OAuthRequired("Could not read the operator's MCP configuration") from None


class _Callback:
    """Single-use random loopback target with strict host and state matching."""

    def __init__(self, issuer: str) -> None:
        self.issuer = issuer
        self.path = "/oauth/" + secrets.token_urlsafe(24)
        self.host = ""
        self.state: str | None = None
        self._result: asyncio.Future[tuple[str, str] | None] = (
            asyncio.get_running_loop().create_future()
        )
        self.tasks: set[asyncio.Task[None]] = set()

    @property
    def uri(self) -> str:
        return f"http://{self.host}{self.path}"

    async def open(self, url: str) -> None:
        self.state = parse_qs(urlsplit(url).query)["state"][0]
        if not await asyncio.to_thread(webbrowser.open_new_tab, url):
            raise OAuthRequired("Unable to open the system browser")

    async def receive(self) -> tuple[str, str]:
        result = await self._result
        if result is None:
            raise OAuthRequired("MCP authorization was declined")
        return result

    def _accept(self, raw: bytes) -> bool:
        if not self.state or self._result.done():
            return False
        request, *headers = raw.decode("ascii").split("\r\n")
        method, target, protocol = request.split(" ")
        path, _, query = target.partition("?")
        hosts = [
            line.partition(":")[2].strip()
            for line in headers
            if line.partition(":")[0].strip().lower() == "host"
        ]
        if (
            method != "GET"
            or protocol != "HTTP/1.1"
            or hosts != [self.host]
            or path != self.path
        ):
            return False
        fields = parse_qs(
            query, strict_parsing=True, keep_blank_values=True, max_num_fields=12
        )
        if (
            any(len(value) != 1 for value in fields.values())
            or not secrets.compare_digest(fields.get("state", [""])[0], self.state)
            or fields.get("iss", [self.issuer])[0] != self.issuer
        ):
            return False
        if "error" in fields:
            self._result.set_result(None)
        elif fields.get("code", [""])[0]:
            self._result.set_result((fields["code"][0], self.state))
        else:
            return False
        return True

    def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Bound connection count and retain tasks for cancellation during teardown."""
        if len(self.tasks) >= 8:
            writer.close()
            return
        task = asyncio.create_task(self._reply(reader, writer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(lambda _: writer.close())

    async def _reply(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                valid = self._accept(raw)
            except (
                UnicodeError,
                ValueError,
                TypeError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
                asyncio.TimeoutError,
            ):
                valid = False
            message = b"Return to Penguin." if valid else b"Invalid callback."
            status = b"200 OK" if valid else b"400 Bad Request"
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Type: text/plain\r\n"
                b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                b"Connection: close\r\n\r\n" + message
            )
            await writer.drain()
        except OSError:
            # Browser closed the local callback tab before reading its reply.
            return
        finally:
            writer.close()


@asynccontextmanager
async def _listen(issuer: str) -> AsyncIterator[_Callback]:
    callback = _Callback(issuer)
    server = await asyncio.start_server(callback.handle, "127.0.0.1", 0, limit=16384)
    callback.host = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        yield callback
    finally:
        server.close()
        pending = list(callback.tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()


async def _run(server: MCPServerConfig, *, logout: bool) -> None:
    from penguin.integrations.mcp.oauth_storage import GrantStore

    store = GrantStore(server)
    if logout:
        await asyncio.to_thread(store.delete)
        return
    from penguin.integrations.mcp.oauth_flow import authorize

    await asyncio.to_thread(store.check_available)
    async with _listen(server.oauth.issuer) as callback:
        await authorize(server, callback)


def main(argv: Sequence[str] | None = None) -> int:
    """Start the local login flow or clear one local desktop grant."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="OAuth server in the operator's config.yml")
    parser.add_argument("--logout", action="store_true", help="Forget this local grant")
    args = parser.parse_args(argv)
    try:
        server = _server(args.name, logout=args.logout)
        asyncio.run(_run(server, logout=args.logout))
    except OAuthRequired as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ImportError:
        print(
            "Install Penguin's mcp and keyring extras with mcp>=1.30,<2.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        return 130
    except OSError:
        print("Unable to start the loopback sign-in callback.", file=sys.stderr)
        return 1
    print("Local MCP credentials removed." if args.logout else "MCP sign-in complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
