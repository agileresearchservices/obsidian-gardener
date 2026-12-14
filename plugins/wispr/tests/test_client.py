"""Against a fake Wispr: no network, no real account."""
import asyncio, json, os, stat, time, urllib.parse

import httpx2
import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from gardener_wispr import cli
from gardener_wispr import client as wispr

PAGES = [{"meetings": [{"id": "a", "title": "Older", "start": "2026-01-01T10:00:00Z", "finalized": True},
                       {"id": "s", "title": "Someone else's", "start": "2026-01-03T10:00:00Z", "shared": True}],
          "has_more": True, "next_cursor": "2"},
         {"meetings": [{"id": "b", "title": "Newer", "start": "2026-01-02T10:00:00Z", "finalized": False}], "has_more": False}]


def fake_server(seen: list):
    server = MCPServer("fake-wispr")

    @server.tool()
    def search_meetings(limit: int = 25, cursor: str = "", since: str = "") -> dict:
        seen.append({"cursor": cursor, "since": since})
        return PAGES[1 if cursor else 0]

    @server.tool()
    def edit_memory(text: str) -> str:
        seen.append("WROTE")
        return "ok"

    return server


async def test_lists_your_own_meetings_across_pages():
    seen: list = []
    async with Client(fake_server(seen)) as c:
        found = await wispr.meetings(c, "2026-01-01")
    assert [m["id"] for m in found] == ["b", "a"]                      # newest first, the shared one left out
    assert seen == [{"cursor": "", "since": "2026-01-01T00:00:00Z"}, {"cursor": "2", "since": "2026-01-01T00:00:00Z"}]


async def test_a_tool_that_is_not_allowed_is_never_sent():
    seen: list = []
    async with Client(fake_server(seen)) as c:
        with pytest.raises(wispr.WisprError):
            await wispr.call(c, "edit_memory", {"text": "x"})
    assert seen == []


async def test_without_a_sign_in_a_worker_is_told_and_nothing_is_asked(tmp_path):
    with pytest.raises(wispr.SignInNeeded):
        async with wispr.session(wispr.TokenFile(tmp_path / "t.json")):
            pass


async def test_the_token_file_is_private(tmp_path):
    store = wispr.TokenFile(tmp_path / "t.json")
    await store.set_tokens(OAuthToken(access_token="a", refresh_token="r", expires_in=3600))
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert cli.status(store)[0] and "renews by itself" in cli.status(store)[1]


async def test_a_restarted_worker_refreshes_an_expired_token_at_the_sign_in_server(tmp_path):
    store = wispr.TokenFile(tmp_path / "t.json")
    await store.set_client_info(OAuthClientInformationFull(client_id="cid", redirect_uris=[wispr.REDIRECT]))
    await store.set_tokens(OAuthToken(access_token="old", refresh_token="r1", expires_in=3600))
    store.write(expires_at=time.time() - 10,
                auth_server={"issuer": "https://auth.example", "authorization_endpoint": "https://auth.example/authorize",
                             "token_endpoint": "https://auth.example/oauth2/token"})
    requests = []

    def answer(request):
        requests.append(request)
        if request.url.host == "auth.example":
            return httpx2.Response(200, json={"access_token": "new", "token_type": "Bearer", "expires_in": 3600})
        return httpx2.Response(200, json={})

    async with httpx2.AsyncClient(auth=wispr.provider(store), transport=httpx2.MockTransport(answer)) as http:
        await http.get(wispr.SERVER)
    refresh, real = requests
    assert str(refresh.url) == "https://auth.example/oauth2/token"
    assert dict(urllib.parse.parse_qsl(refresh.content.decode()))["refresh_token"] == "r1"
    assert real.headers["Authorization"] == "Bearer new"
    saved = json.loads(store.path.read_text())
    assert saved["tokens"]["refresh_token"] == "r1" and saved["expires_at"] > time.time()


async def test_a_sign_in_that_fails_keeps_the_working_one(tmp_path, monkeypatch):
    store = wispr.TokenFile(tmp_path / "t.json")
    store.write(tokens={"access_token": "keep"})

    class Listener:
        def close(self):
            pass

    async def listen(result, expected):
        return Listener()

    def broken(*a, **k):
        raise wispr.WisprError("cancelled")

    monkeypatch.setattr(wispr, "_serve_callback", listen)
    monkeypatch.setattr(wispr, "session", broken)
    with pytest.raises(wispr.WisprError):
        await wispr.login(store)
    assert store.read()["tokens"]["access_token"] == "keep" and [p.name for p in tmp_path.iterdir()] == ["t.json"]


def test_an_expired_sign_in_that_cannot_renew_is_not_reported_as_fine(tmp_path):
    store = wispr.TokenFile(tmp_path / "token.json")
    store.write(tokens={"access_token": "a"}, expires_at=1.0)
    assert cli.status(store)[0] is False
    store.write(tokens={"access_token": "a", "refresh_token": "r"})
    assert cli.status(store)[0] is True


async def test_only_the_answer_to_this_sign_in_is_accepted(monkeypatch):
    monkeypatch.setattr(wispr, "PORT", 0)                     # any free port
    result = asyncio.get_running_loop().create_future()
    server = await wispr._serve_callback(result, {"state": "mine"})
    port = server.sockets[0].getsockname()[1]

    async def get(query: str) -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"GET /callback?{query} HTTP/1.1\r\n\r\n".encode())
        status = (await reader.readline()).decode()
        writer.close()
        return status.split()[1]
    try:
        assert await get("code=theirs&state=other") == "404" and await get("error=x") == "404" and not result.done()
        assert await get("code=ours&state=mine") == "200" and result.result()["code"] == "ours"
    finally:
        server.close()
