import asyncio, contextlib, http.server, json, threading, urllib.error, urllib.request
from types import SimpleNamespace as NS

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from gardener import chat_activities as chat_acts, worker as gw
from gardener.chat_flow import ChatWorkflow
from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE
from gardener_ui import chat as chat_tab, web



def reply(*blocks, stop="end_turn"):
    return NS(stop_reason=stop, content=list(blocks), usage=NS(input_tokens=10, output_tokens=5))


class _Stream:
    """What `client.messages.stream(...)` returns: a context manager with the reply's text in pieces, then the whole message."""
    def __init__(self, reply):
        self.reply = reply

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def text_stream(self):
        for b in self.reply.content:
            if b.type == "text":
                half = len(b.text) // 2
                yield from (p for p in (b.text[:half], b.text[half:]) if p)

    def get_final_message(self):
        return self.reply


class Script:
    def __init__(self, *replies):
        self.replies, self.messages = list(replies), self

    def stream(self, **kw):
        return _Stream(self.replies.pop(0))


@pytest.fixture
def home(tmp_path):
    v = tmp_path / "vault"
    v.mkdir()
    (v / "Plan.md").write_text("# Plan\nship soon\n")
    h = tmp_path / "home"
    h.mkdir()
    (h / "config.json").write_text(json.dumps({"vault": str(v)}))
    return h


@contextlib.contextmanager
def serving(home, address="127.0.0.1:1"):
    app = web.App(home, address, "http://127.0.0.1:1", "none", 1)
    httpd = web.serve(app, 0)
    app.port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield app
    finally:
        httpd.shutdown()
        httpd.server_close()


def call(app, path, body=None, method=None, **headers):
    h = {"Host": f"127.0.0.1:{app.port}", **headers}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{app.port}{path}", data, h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}") if r.headers["Content-Type"].startswith("application/json") else r.read().decode()
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        return e.code, json.loads(raw) if raw.startswith("{") else raw


def good(app, **extra):
    o = f"http://127.0.0.1:{app.port}"
    return {"X-Chat-Token": app.chat.token, "Origin": o, "Content-Type": "application/json", **extra}


def test_every_method_checks_the_host(home):
    with serving(home) as app:
        for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"):
            assert call(app, "/", {} if method == "POST" else None, method, Host="evil.test")[0] == 403, method
            assert call(app, "/api/chat/conversations", {} if method == "POST" else None, method, **{"Host": "evil.test:80", **good(app)})[0] == 403


def test_the_api_needs_the_token_and_writes_need_origin_and_json(home):
    with serving(home) as app:
        assert call(app, "/api/chat/conversations")[0] == 403
        assert call(app, "/api/chat/conversations", **{"X-Chat-Token": "wrong"})[0] == 403
        assert call(app, "/api/chat/conversations", **{"X-Chat-Token": app.chat.token})[0] == 200
        t = {"X-Chat-Token": app.chat.token, "Content-Type": "application/json"}
        assert call(app, "/api/chat/conversations", {}, **t)[0] == 403                                   # no Origin
        assert call(app, "/api/chat/conversations", {}, **{**t, "Origin": "http://evil.test"})[0] == 403
        assert call(app, "/api/chat/conversations", {}, **{**good(app), "Content-Type": "text/plain"})[0] == 415
        assert call(app, "/", {}, "POST", **good(app))[0] == 405                                    # no write outside the chat API
        assert call(app, "/api/chat/conversations", {}, "PUT", **good(app))[0] == 405
        assert call(app, "/api/chat/conversations/chat-x/messages", {"text": "x"}, **good(app))[0] == 404
        assert call(app, "/api/chat/conversations/../../etc/passwd", **good(app))[0] == 404


def test_the_page_is_served_with_a_strict_policy_and_no_inline_script(home):
    with serving(home) as app:
        code, page = call(app, "/chat")
        assert code == 200 and app.chat.token in page and "<script src=/chat.js>" in page and "onclick" not in page
        assert app.chat.token not in call(app, "/")[1]                                              # only the Chat page carries it
        req = urllib.request.Request(f"http://127.0.0.1:{app.port}/chat", headers={"Host": f"127.0.0.1:{app.port}"})
        csp = urllib.request.urlopen(req).headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
        assert "media-src 'self' blob:" in csp and "id=testv" in page                                 # the voice's audio is a blob: without this the browser silently refuses it
        assert "function md(" in chat_tab.JS and "insertAdjacentHTML" not in chat_tab.JS   # replies show bold, lists and code, built as nodes: model text never becomes markup
        assert "id=speak" in page and "id=talk" not in page and "SpeechRecognition" not in chat_tab.JS                   # voice is explained, and both parts start off
        assert "checked" not in page.split("id=speak")[1].split(">")[0] and "requestSubmit" in chat_tab.JS and "fetch" not in chat_tab.JS.split("function say")[1].split("}")[0]
        assert "innerHTML" not in chat_tab.JS                                                       # model text only via textContent


def test_chat_is_refused_when_claude_is_off(home):
    (home / "config.json").write_text(json.dumps({"vault": "x", "claude": False}))
    with serving(home) as app:
        code, body = call(app, "/api/chat/conversations", {}, **good(app))
        assert code == 403 and "turned off" in body["error"]


def test_too_large_or_malformed_bodies_are_refused(home):
    with serving(home) as app:
        assert call(app, "/api/chat/conversations", {"x": "y" * 30_000}, **good(app))[0] == 413
        req = urllib.request.Request(f"http://127.0.0.1:{app.port}/api/chat/conversations", b"[1]", {"Host": f"127.0.0.1:{app.port}", **good(app)})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 400


def read_events(app, convo, stop):
    """Read the page's server-sent events for a conversation until `stop(event)` says so (or the stream closes)."""
    req = urllib.request.Request(f"http://127.0.0.1:{app.port}/api/chat/conversations/{convo}/stream",
                                 headers={"Host": f"127.0.0.1:{app.port}", "X-Chat-Token": app.chat.token})
    events = []
    with urllib.request.urlopen(req, timeout=60) as r:
        for raw in r:
            line = raw.decode().strip()
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
                if stop(events[-1]) or events[-1]["k"] == "closed":
                    break
    return events


@pytest.mark.asyncio
async def test_a_conversation_through_the_page_api(home, monkeypatch):
    monkeypatch.setattr("gardener.rerank.new_client", lambda: (_ for _ in ()).throw(RuntimeError("no")))
    tool = NS(type="tool_use", id="tu_1", name="propose_replace_note", input={"path": "Plan.md", "text": "# Plan\nship tomorrow\n"})
    model = Script(reply(tool, stop="tool_use"), reply(NS(type="text", text="I proposed the change.")))
    monkeypatch.setattr(chat_acts, "_client", lambda: model)
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    plan = home.parent / "vault" / "Plan.md"
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ChatWorkflow], activities=gw.READ), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=gw.WRITE), Worker(env.client, task_queue=LLM_QUEUE, activities=gw.LLM):
            with serving(home, env.client.service_client.config.target_host) as app:
                io = lambda *a, **k: asyncio.to_thread(call, app, *a, **k)
                code, made = await io("/api/chat/conversations", {}, **good(app))
                assert code == 200
                convo = made["id"]
                watching = asyncio.create_task(asyncio.to_thread(read_events, app, convo, lambda e: e["k"] == "status" and e["t"] == "idle"))
                await asyncio.sleep(1)                                                                      # the stream follows from now on
                assert (await io(f"/api/chat/conversations/{convo}/messages", {"text": "change the plan"}, **good(app)))[0] == 200
                for _ in range(200):
                    code, view = await io(f"/api/chat/conversations/{convo}", **{"X-Chat-Token": app.chat.token})
                    if view["state"] and view["state"]["status"] == "idle" and view["pending"]:
                        break
                    await asyncio.sleep(0.05)
                card = view["pending"][0]
                events = await asyncio.wait_for(watching, 30)
                assert "".join(e["t"] for e in events if e["k"] == "text") == "I proposed the change."     # the reply arrived live, in pieces
                assert [e["k"] for e in events if e["k"] != "text"] == ["status", "tool", "approval", "status"]
                assert view["temporal_url"].endswith(f"/workflows/{convo}") and view["context"]["read"] == []
                assert plan.read_text() == "# Plan\nship soon\n" and "+ship tomorrow" in card["diff"]       # shown, not written
                assert [m["role"] for m in view["messages"]][:1] == ["user"] and view["messages"][-1]["text"] == "I proposed the change."
                bad = await io(f"/api/chat/conversations/{convo}/decide", {"approval_id": card["id"], "digest": "0" * 64, "accept": True}, **good(app))
                assert bad[0] == 409 and plan.read_text() == "# Plan\nship soon\n"
                ok = await io(f"/api/chat/conversations/{convo}/decide", {"approval_id": card["id"], "digest": card["digest"], "accept": True}, **good(app))
                assert ok == (200, {"result": "applied"}) and plan.read_text() == "# Plan\nship tomorrow\n"
                listing = (await io("/api/chat/conversations", **{"X-Chat-Token": app.chat.token}))[1]["conversations"]
                assert [c["id"] for c in listing] == [convo]


class _FakeVoice(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"ready": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        said = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["text"]
        body = b"RIFF" + said.encode()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_the_local_voice_is_used_through_the_guarded_api(home, monkeypatch):
    voice = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeVoice)
    threading.Thread(target=voice.serve_forever, daemon=True).start()
    try:
        with serving(home) as app:
            monkeypatch.setattr(chat_tab, "SPEECH_URL", "http://127.0.0.1:1")                      # no voice running
            assert call(app, "/api/chat/speech", **good(app))[1] == {"speech": False}
            assert call(app, "/api/chat/speak", {"text": "hi"}, **good(app))[0] == 502
            monkeypatch.setattr(chat_tab, "SPEECH_URL", f"http://127.0.0.1:{voice.server_address[1]}")
            app.chat._speech_at = 0
            assert call(app, "/api/chat/speech", **good(app))[1] == {"speech": True}
            assert call(app, "/api/chat/speak", {"text": "hello"}, **good(app)) == (200, "RIFFhello")
            assert call(app, "/api/chat/speak", {"text": "hello"}, **{"Content-Type": "application/json"})[0] == 403   # needs the token
            assert call(app, "/api/chat/speak", {"text": "hello"}, **{**good(app), "Origin": "http://evil.test"})[0] == 403
    finally:
        voice.shutdown()
        voice.server_close()


def test_open_streams_are_capped(home, monkeypatch):
    from gardener_ui import web
    monkeypatch.setattr(web.Handler, "streams", web.MAX_STREAMS)
    with serving(home) as app:
        convo = "chat-" + "0" * 8 + "-0000-0000-0000-" + "0" * 12
        assert call(app, f"/api/chat/conversations/{convo}/stream", **{"X-Chat-Token": app.chat.token})[0] == 429
