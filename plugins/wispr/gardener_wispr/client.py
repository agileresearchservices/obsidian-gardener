"""A read-only client for Wispr Flow's MCP server: sign-in, stored tokens, and the two tools Gardener may call."""
from __future__ import annotations
import asyncio, json, os, time, urllib.parse, webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.auth import OAuthClientProvider, OAuthFlowError, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata,
                             OAuthToken, ProtectedResourceMetadata)

from gardener import paths

SERVER = "https://api.wisprflow.ai/connect/mcp"
PORT = 8766                                                  # the sign-in redirect comes back here, once
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
ALLOWED = frozenset({"search_meetings", "get_meeting"})      # the server also offers tools that write: never called
SIGN_IN = "not signed in to Wispr Flow: run `gardener wispr login`"


class WisprError(Exception):
    pass


class SignInNeeded(WisprError):
    pass


class TokenFile(TokenStorage):
    """Tokens, the registered client and where to refresh them, in one owner-only file."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else paths.home() / "wispr_token.json"

    def read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def write(self, **values) -> None:
        data = {**self.read(), **values}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    async def get_tokens(self):
        t = self.read().get("tokens")
        return OAuthToken.model_validate(t) if t else None

    async def set_tokens(self, tokens) -> None:
        expires = time.time() + tokens.expires_in - 60 if tokens.expires_in else None
        self.write(tokens=tokens.model_dump(mode="json", exclude_none=True), expires_at=expires)

    async def get_client_info(self):
        c = self.read().get("client")
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def set_client_info(self, client_info) -> None:
        self.write(client=client_info.model_dump(mode="json", exclude_none=True))


class Provider(OAuthClientProvider):
    """The library's provider, remembering two things across restarts that it otherwise keeps only in memory: when the token
    expires, and where to refresh it. Without them a restarted worker sends a dead token and then asks for a browser."""

    async def _initialize(self) -> None:
        await super()._initialize()
        saved, ctx = self.context.storage.read(), self.context
        ctx.token_expiry_time = saved.get("expires_at")
        if saved.get("auth_server"):
            ctx.oauth_metadata = OAuthMetadata.model_validate(saved["auth_server"])
        if saved.get("resource"):
            ctx.protected_resource_metadata = ProtectedResourceMetadata.model_validate(saved["resource"])

    def save_servers(self) -> None:
        found = {"auth_server": self.context.oauth_metadata, "resource": self.context.protected_resource_metadata}
        self.context.storage.write(**{k: v.model_dump(mode="json", exclude_none=True) for k, v in found.items() if v})


def provider(storage: TokenFile, redirect=None, callback=None) -> Provider:
    metadata = OAuthClientMetadata(client_name="Obsidian Gardener", redirect_uris=[REDIRECT], token_endpoint_auth_method="none",
                                   grant_types=["authorization_code", "refresh_token"], scope="openid offline_access")
    return Provider(SERVER, metadata, storage, redirect, callback)


def _find(e: BaseException, kind: type) -> BaseException | None:
    """The first error of `kind`, looking inside the exception groups that task groups wrap errors in."""
    if isinstance(e, kind):
        return e
    for inner in getattr(e, "exceptions", ()):
        found = _find(inner, kind)
        if found:
            return found
    return None


@asynccontextmanager
async def session(storage: TokenFile | None = None, redirect=None, callback=None):
    """A connected MCP client. Without browser handlers (a worker) a missing or dead sign-in raises SignInNeeded."""
    storage = storage or TokenFile()
    if redirect is None and not storage.read().get("tokens"):
        raise SignInNeeded(SIGN_IN)
    auth = provider(storage, redirect, callback)
    try:
        async with httpx2.AsyncClient(auth=auth, follow_redirects=True, timeout=httpx2.Timeout(30, read=300)) as http:
            async with Client(streamable_http_client(SERVER, http_client=http)) as client:
                auth.save_servers()
                yield client
    except BaseException as e:
        if redirect is None and _find(e, OAuthFlowError):
            raise SignInNeeded(SIGN_IN) from e
        ours = _find(e, WisprError)          # task groups wrap errors: callers expect the error itself
        if ours and ours is not e:
            raise ours from None
        raise


async def call(client, tool: str, arguments: dict) -> dict:
    if tool not in ALLOWED:
        raise WisprError(f"Gardener does not call the Wispr tool {tool!r}")
    result = await client.call_tool(tool, arguments)
    text = "".join(getattr(c, "text", "") for c in result.content)
    if result.is_error:
        raise WisprError(f"{tool} failed: {text[:200]}")
    data = result.structured_content
    if data is None:
        try:
            data = json.loads(text)
        except ValueError as e:
            raise WisprError(f"{tool} returned something that is not JSON") from e
    return data


async def meetings(client, since: str = "") -> list[dict]:
    """Your own meetings that started on or after `since` (ISO date or time), newest first. Shared ones are left out."""
    out, cursor = [], ""
    while True:
        args = {"limit": 200}                                   # sorted by modification: the only order that pages
        if since:
            args["since"] = since if "T" in since else f"{since}T00:00:00Z"
        if cursor:
            args["cursor"] = cursor
        page = await call(client, "search_meetings", args)
        out += [m for m in page.get("meetings", []) if not m.get("shared")]
        cursor = page.get("next_cursor") or ""
        if not (page.get("has_more") and cursor):
            break
    if page.get("truncated"):
        raise WisprError("more than 1,000 meetings match: give a later --since")
    return sorted(out, key=lambda m: m.get("start") or "", reverse=True)


async def _serve_callback(result: asyncio.Future, expected: dict) -> asyncio.Server:
    """Takes the one answer that carries the `state` this sign-in sent; anything else that calls is turned away."""
    async def handle(reader, writer):
        line = (await reader.readline()).decode("latin-1").split(" ")
        url = urllib.parse.urlsplit(line[1] if len(line) > 1 else "")
        q = dict(urllib.parse.parse_qsl(url.query))
        ok = url.path == "/callback" and ("code" in q or "error" in q) and q.get("state") == expected.get("state")
        body = "Signed in. You can close this tab." if ok and "code" in q else "Sign-in did not complete."
        writer.write(f"HTTP/1.1 {200 if ok else 404} OK\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                     f"Connection: close\r\n\r\n{body}".encode())
        await writer.drain()
        writer.close()
        if ok and not result.done():
            result.set_result(q)

    return await asyncio.start_server(handle, "127.0.0.1", PORT)


async def login(storage: TokenFile | None = None, timeout: float = 300) -> int:
    """Sign in through the browser and keep the tokens. Returns how many meetings are visible, as a check."""
    storage = storage or TokenFile()
    result: asyncio.Future = asyncio.get_running_loop().create_future()
    expected: dict = {}
    server = await _serve_callback(result, expected)

    async def redirect(url: str) -> None:
        expected["state"] = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)).get("state")
        print(f"Opening your browser to sign in. If nothing opens, visit:\n{url}")
        webbrowser.open(url)

    async def callback() -> AuthorizationCodeResult:
        q = await asyncio.wait_for(result, timeout)
        if "code" not in q:
            raise WisprError(f"sign-in was refused: {q.get('error_description') or q.get('error')}")
        return AuthorizationCodeResult(code=q["code"], state=q.get("state"), iss=q.get("iss"))

    fresh = TokenFile(storage.path.with_name(storage.path.stem + ".new.json"))
    try:
        fresh.clear()                                         # start clean: a fresh client registration and fresh tokens
        async with session(fresh, redirect, callback) as client:
            count = len(await meetings(client))
        os.replace(fresh.path, storage.path)                  # only now: a failed sign-in keeps the one that works
        return count
    finally:
        fresh.clear()
        server.close()
