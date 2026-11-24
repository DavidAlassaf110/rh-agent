"""Connection to Robinhood's official Agentic Trading MCP server.

- OAuth 2.1 (PKCE + dynamic client registration) is handled by the MCP SDK; tokens are
  cached in data/rh_oauth.json (keep that file out of git, it is in .gitignore).
- Write tools (anything that places, cancels or changes something) are refused unless the
  caller passes allow_write=True. Only LiveBroker does that, and only after the risk engine.
"""

from __future__ import annotations

import asyncio
import json
import os
import webbrowser
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

MCP_URL = os.environ.get("RH_MCP_URL", "https://agent.robinhood.com/mcp/trading")
CALLBACK_PORT = int(os.environ.get("RH_OAUTH_CALLBACK_PORT", "8765"))
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/callback"

# Tools that change state. Everything else is treated as read-only.
WRITE_TOOLS = {
    "place_equity_order", "cancel_equity_order",
    "place_option_order", "cancel_option_order",
    "place_crypto_order", "cancel_crypto_order",
    "create_watchlist", "update_watchlist", "follow_watchlist", "unfollow_watchlist",
    "add_to_watchlist", "remove_from_watchlist", "add_option_to_watchlist", "remove_option_from_watchlist",
    "create_scan", "update_scan_filters", "update_scan_config",
}
# This agent only ever needs these two write tools. Options/crypto are deliberately excluded.
AGENT_WRITE_TOOLS = {"place_equity_order", "cancel_equity_order"}


class ToolError(RuntimeError):
    pass


class WriteBlocked(PermissionError):
    pass


class FileTokenStorage(TokenStorage):
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, indent=2))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    async def get_tokens(self) -> OAuthToken | None:
        t = self._load().get("tokens")
        return OAuthToken(**t) if t else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._load()
        data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        self._save(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        c = self._load().get("client_info")
        return OAuthClientInformationFull(**c) if c else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._load()
        data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)
        self._save(data)


async def _redirect_handler(url: str) -> None:
    print("\nOpen this URL to authorize rh-agent with Robinhood:\n\n  " + url + "\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass


async def _callback_handler() -> AuthorizationCodeResult:
    """Wait for Robinhood to redirect back to http://localhost:<port>/callback."""
    loop = asyncio.get_running_loop()
    result: asyncio.Future[AuthorizationCodeResult] = loop.create_future()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = (await reader.readline()).decode(errors="replace")
        path = line.split(" ")[1] if " " in line else "/"
        qs = parse_qs(urlparse(path).query)
        body = b"rh-agent is authorized. You can close this tab."
        if "code" not in qs:
            body = b"No authorization code received."
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\n\r\n" + body)
        await writer.drain()
        writer.close()
        if "code" in qs and not result.done():
            result.set_result(AuthorizationCodeResult(
                code=qs["code"][0], state=qs.get("state", [None])[0], iss=qs.get("iss", [None])[0]))

    server = await asyncio.start_server(handle, "127.0.0.1", CALLBACK_PORT)
    async with server:
        return await asyncio.wait_for(result, timeout=300)


class RobinhoodMCP:
    """Async context manager around one MCP session."""

    def __init__(self, token_path: Path, interactive: bool = False):
        self.token_path = token_path
        self.interactive = interactive
        self._stack = AsyncExitStack()
        self.session: ClientSession | None = None

    async def __aenter__(self) -> "RobinhoodMCP":
        auth = OAuthClientProvider(
            server_url=MCP_URL,
            client_metadata=OAuthClientMetadata(
                client_name="rh-agent",
                redirect_uris=[REDIRECT_URI],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            ),
            storage=FileTokenStorage(self.token_path),
            redirect_handler=_redirect_handler if self.interactive else _no_browser,
            callback_handler=_callback_handler if self.interactive else _no_callback,
        )
        try:
            http = await self._stack.enter_async_context(create_mcp_http_client(auth=auth))
            read, write = await self._stack.enter_async_context(streamable_http_client(MCP_URL, http_client=http))
            self.session = await self._stack.enter_async_context(ClientSession(read, write))
            await self.session.initialize()
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.aclose()

    async def list_tools(self) -> list[dict]:
        assert self.session
        res = await self.session.list_tools()
        return [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema,
             "output_schema": t.output_schema}
            for t in res.tools
        ]

    async def call(self, name: str, args: dict[str, Any] | None = None, *, allow_write: bool = False) -> Any:
        assert self.session
        if name in WRITE_TOOLS and not (allow_write and name in AGENT_WRITE_TOOLS):
            raise WriteBlocked(f"write tool {name!r} blocked")
        res = await self.session.call_tool(name, args or {})
        if getattr(res, "is_error", False):
            raise ToolError(f"{name}: {_text(res)}")
        structured = getattr(res, "structured_content", None)
        if structured is not None:
            return structured
        text = _text(res)
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"text": text}


def _text(res: Any) -> str:
    return "\n".join(getattr(c, "text", "") for c in (getattr(res, "content", None) or []))


async def _no_browser(url: str) -> None:
    raise ToolError("Robinhood authorization expired or missing. Run `rh-agent auth` on a machine with a browser.")


async def _no_callback() -> AuthorizationCodeResult:
    raise ToolError("Robinhood authorization expired or missing. Run `rh-agent auth`.")
