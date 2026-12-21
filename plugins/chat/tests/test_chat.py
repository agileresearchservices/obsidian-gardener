import asyncio, contextlib, json, threading, urllib.error, urllib.request
from types import SimpleNamespace as NS

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from gardener import chat_activities as chat_acts, worker as gw
from gardener.chat_flow import ChatWorkflow
from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE
from gardener_chat import server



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
    app = server.App(home, address, 1)
    httpd = server.serve(app, 0)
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
    return {"X-Chat-Token": app.token, "Origin": o, "Content-Type": "application/json", **extra}


def test_every_method_checks_the_host(home):
    with serving(home) as app:
        for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"):
            assert call(app, "/", {} if method == "POST" else None, method, Host="evil.test")[0] == 403, method
            assert call(app, "/api/conversations", {} if method == "POST" else None, method, **{"Host": "evil.test:80", **good(app)})[0] == 403


def test_the_api_needs_the_token_and_writes_need_origin_and_json(home):
    with serving(home) as app:
        assert call(app, "/api/conversations")[0] == 403
        assert call(app, "/api/conversations", **{"X-Chat-Token": "wrong"})[0] == 403
        assert call(app, "/api/conversations", **{"X-Chat-Token": app.token})[0] == 200
        t = {"X-Chat-Token": app.token, "Content-Type": "application/json"}
        assert call(app, "/api/conversations", {}, **t)[0] == 403                                   # no Origin
        assert call(app, "/api/conversations", {}, **{**t, "Origin": "http://evil.test"})[0] == 403
        assert call(app, "/api/conversations", {}, **{**good(app), "Content-Type": "text/plain"})[0] == 415
        assert call(app, "/", {}, "POST", **good(app))[0] == 405                                    # no write outside /api
        assert call(app, "/api/conversations/chat-x/messages", {"text": "x"}, **good(app))[0] == 404
        assert call(app, "/api/conversations/../../etc/passwd", **good(app))[0] == 404


def test_the_page_is_served_with_a_strict_policy_and_no_inline_script(home):
    with serving(home) as app:
        code, page = call(app, "/")
        assert code == 200 and app.token in page and "<script src=/app.js>" in page and "onclick" not in page
        req = urllib.request.Request(f"http://127.0.0.1:{app.port}/", headers={"Host": f"127.0.0.1:{app.port}"})
        csp = urllib.request.urlopen(req).headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
        assert "innerHTML" not in server.JS                                                          # model text only via textContent


def test_chat_is_refused_when_claude_is_off(home):
    (home / "config.json").write_text(json.dumps({"vault": "x", "claude": False}))
    with serving(home) as app:
        code, body = call(app, "/api/conversations", {}, **good(app))
        assert code == 403 and "turned off" in body["error"]


def test_too_large_or_malformed_bodies_are_refused(home):
    with serving(home) as app:
        assert call(app, "/api/conversations", {"x": "y" * 30_000}, **good(app))[0] == 413
        req = urllib.request.Request(f"http://127.0.0.1:{app.port}/api/conversations", b"[1]", {"Host": f"127.0.0.1:{app.port}", **good(app)})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 400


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
                code, made = await io("/api/conversations", {}, **good(app))
                assert code == 200
                convo = made["id"]
                assert (await io(f"/api/conversations/{convo}/messages", {"text": "change the plan"}, **good(app)))[0] == 200
                for _ in range(200):
                    code, view = await io(f"/api/conversations/{convo}", **{"X-Chat-Token": app.token})
                    if view["state"] and view["state"]["status"] == "idle" and view["pending"]:
                        break
                    await asyncio.sleep(0.05)
                card = view["pending"][0]
                assert plan.read_text() == "# Plan\nship soon\n" and "+ship tomorrow" in card["diff"]       # shown, not written
                assert [m["role"] for m in view["messages"]][:1] == ["user"] and view["messages"][-1]["text"] == "I proposed the change."
                bad = await io(f"/api/conversations/{convo}/decide", {"approval_id": card["id"], "digest": "0" * 64, "accept": True}, **good(app))
                assert bad[0] == 409 and plan.read_text() == "# Plan\nship soon\n"
                ok = await io(f"/api/conversations/{convo}/decide", {"approval_id": card["id"], "digest": card["digest"], "accept": True}, **good(app))
                assert ok == (200, {"result": "applied"}) and plan.read_text() == "# Plan\nship tomorrow\n"
                listing = (await io("/api/conversations", **{"X-Chat-Token": app.token}))[1]["conversations"]
                assert [c["id"] for c in listing] == [convo]
