"""gardener chat: the local page and API for the chat workflow. 127.0.0.1 only.

Every request, whatever the method, must carry this computer's Host header (DNS rebinding); every request to /api must carry the
per-process token (the page gets it when it is loaded; another site's page cannot read it) and every write must also come from this page's
own Origin and say it is JSON. Model text is only ever put on the page with textContent. Claude must be on: with `"claude": false` nothing starts."""
from __future__ import annotations
import argparse, asyncio, hmac, json, re, secrets, sys, threading, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from gardener import chat_store
from gardener.paths import HOME, temporal_address
from gardener.settings import claude_allowed, load_settings

PORT = 8766
MAX_BODY = 20_000
ROUTE = re.compile(r"^/api/conversations/(chat-[0-9a-f-]{36})(?:/(messages|decide|cancel))?$")


class App:
    def __init__(self, home: Path, address: str, port: int = PORT) -> None:
        self.home, self.address, self.port = home, address, port
        self.token = secrets.token_urlsafe(32)
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.client = None

    def temporal(self, work, timeout: float = 30):
        async def go():
            if self.client is None:
                from temporalio.client import Client
                self.client = await asyncio.wait_for(Client.connect(self.address), 5)
            return await work(self.client)
        try:
            return asyncio.run_coroutine_threadsafe(go(), self.loop).result(timeout)
        except Exception:
            self.client = None
            raise

    # --- what the page asks for ---

    def _input(self, convo: str):
        from gardener.chat_flow import ChatInput
        conf = load_settings(self.home)
        return ChatInput(convo, str(Path(conf.get("vault", "")).expanduser()), str(self.home), sqlite_path=str(self.home / "index.db"),
                         ollama_url=conf.get("ollama_url", "http://localhost:11434"), embed_model=conf.get("embed_model", "nomic-embed-text"),
                         **({"model": conf["chat_model"]} if isinstance(conf.get("chat_model"), str) else {}))

    def _ensure(self, convo: str) -> None:
        """Make sure the conversation's workflow is running (it ends after 30 idle minutes; the transcript stays)."""
        from gardener.chat_flow import ChatWorkflow
        from gardener.workflows import SLOW_QUEUE
        from temporalio.common import WorkflowIDConflictPolicy

        async def go(c):
            await c.start_workflow(ChatWorkflow.run, self._input(convo), id=convo, task_queue=SLOW_QUEUE,
                                   id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING)
        self.temporal(go)

    def new(self) -> dict:
        if not claude_allowed(self.home):
            raise PermissionError('Claude is turned off in Gardener\'s config.json ("claude": false), so the chat is off. Run `gardener setup` to change it.')
        convo = f"chat-{uuid.uuid4()}"
        self._ensure(convo)
        return {"id": convo}

    def conversation(self, convo: str) -> dict:
        from gardener.chat_flow import ChatWorkflow
        state = None

        async def go(c):
            return await c.get_workflow_handle(convo).query(ChatWorkflow.state)
        try:
            s = self.temporal(go, 10)
            state = {"status": s.status, "queued": s.queued, "tokens_used": s.tokens_used, "token_budget": s.token_budget, "turns": s.turns,
                     "last_error": s.last_error, "timeline": s.timeline, "workflow_id": convo}
            pending = []
            for p in s.pending:
                data = chat_store.load_proposal(self.home, convo, p.id) or {}
                pending.append({"id": p.id, "op": p.op, "path": p.path, "digest": p.digest, "diff": data.get("diff", ""), "memory": bool(data.get("memory"))})
        except Exception:  # noqa: BLE001 - not running (idle timeout), or Temporal is down: the transcript still shows
            pending = []
        shown = []
        for m in chat_store.load(self.home, convo):
            c = m["content"]
            if isinstance(c, str):
                shown.append({"role": "gardener" if c.startswith("[Gardener]") else m["role"], "text": c})
            elif m["role"] == "assistant":
                shown.append({"role": "assistant", "text": "".join(b.get("text", "") for b in c if b.get("type") == "text"),
                              "tools": [b["name"] for b in c if b.get("type") == "tool_use"]})
        return {"id": convo, "messages": shown, "state": state, "pending": pending}

    def send(self, convo: str, text: str) -> dict:
        from gardener.chat_flow import ChatWorkflow, SendMessage
        if not claude_allowed(self.home):
            raise PermissionError("Claude is turned off in Gardener's config.json")
        self._ensure(convo)

        async def go(c):
            return await c.get_workflow_handle(convo).execute_update(ChatWorkflow.send_message, SendMessage(text), id=str(uuid.uuid4()))
        return {"n": self.temporal(go)}

    def decide(self, convo: str, approval: str, digest: str, accept: bool) -> dict:
        from gardener.chat_flow import ChatWorkflow, Decide

        async def go(c):
            return await c.get_workflow_handle(convo).execute_update(ChatWorkflow.decide, Decide(approval, digest, accept), id=str(uuid.uuid4()))
        return {"result": self.temporal(go, 360)}

    def cancel(self, convo: str) -> dict:
        from gardener.chat_flow import ChatWorkflow

        async def go(c):
            await c.get_workflow_handle(convo).signal(ChatWorkflow.cancel_turn)
        self.temporal(go)
        return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "gardener-chat"

    def log_message(self, *args) -> None:   # never log requests: what is said here is as private as a note
        pass

    def _send(self, code: int, body: str | dict, kind: str = "text/html; charset=utf-8") -> None:
        if isinstance(body, dict):
            body, kind = json.dumps(body), "application/json"
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                                                    "frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _guard(self, write: bool) -> bool:
        """False (and the refusal is sent) unless this is a request the page itself could have made."""
        port = self.app.port
        own = (f"127.0.0.1:{port}", f"localhost:{port}")
        if self.headers.get("Host", "") not in own:
            self._send(403, "forbidden", "text/plain")
            return False
        if self.path.startswith("/api/"):
            if not hmac.compare_digest(self.headers.get("X-Chat-Token", ""), self.app.token):
                self._send(403, {"error": "missing or wrong token: reload the page"})
                return False
            if write:
                if self.headers.get("Origin", "") not in tuple(f"http://{h}" for h in own):
                    self._send(403, {"error": "wrong origin"})
                    return False
                if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                    self._send(415, {"error": "send JSON"})
                    return False
        elif write:
            self._send(405, "not allowed", "text/plain")
            return False
        return True

    def do_GET(self) -> None:
        if not self._guard(False):
            return
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, PAGE.replace("__TOKEN__", self.app.token))
        if path == "/app.js":
            return self._send(200, JS, "text/javascript; charset=utf-8")
        if path == "/app.css":
            return self._send(200, CSS, "text/css; charset=utf-8")
        if path == "/api/conversations":
            return self._send(200, {"conversations": chat_store.conversations(self.app.home)})
        m = ROUTE.match(path)
        if m and not m.group(2) and chat_store.ID.match(m.group(1)):
            return self._send(200, self.app.conversation(m.group(1)))
        self._send(404, "not found", "text/plain")

    def do_POST(self) -> None:
        if not self._guard(True):
            return
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY:
                return self._send(413, {"error": "too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "bad request"})
        try:
            if path == "/api/conversations":
                return self._send(200, self.app.new())
            m = ROUTE.match(path)
            if not m or not m.group(2) or not chat_store.ID.match(m.group(1)):
                return self._send(404, "not found", "text/plain")
            convo, what = m.group(1), m.group(2)
            if what == "messages":
                return self._send(200, self.app.send(convo, str(body.get("text", ""))))
            if what == "cancel":
                return self._send(200, self.app.cancel(convo))
            return self._send(200, self.app.decide(convo, str(body.get("approval_id", "")), str(body.get("digest", "")), body.get("accept") is True))
        except PermissionError as err:
            self._send(403, {"error": str(err)})
        except Exception as err:  # noqa: BLE001 - say what kind of thing went wrong, never more
            cause = getattr(err, "cause", None)
            why = getattr(cause, "message", "") if cause is not None else ""
            self._send(409 if why else 502, {"error": why or f"could not reach the chat ({type(err).__name__}). Is Temporal running?"})

    def _other(self) -> None:
        if self._guard(False):   # the Host check applies to every method, then none of these is allowed
            self._send(405, "not allowed", "text/plain")

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _other


def serve(app: App, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), type("BoundHandler", (Handler,), {"app": app}))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gardener chat", description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-open", action="store_true", help="do not open a browser (the service uses this)")
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--address", default=temporal_address(), help="Temporal server")
    a = ap.parse_args(argv)
    app = App(Path(a.home).expanduser(), a.address, a.port)
    try:
        server = serve(app, a.port)
    except OSError as err:
        print(f"cannot listen on 127.0.0.1:{a.port} ({err.strerror}). Is the chat already running (the `chat` service)?", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{a.port}"
    print(f"Gardener chat at {url} (only this computer can reach it; Ctrl-C stops it)", flush=True)
    if not a.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<meta name=chat-token content="__TOKEN__"><title>Gardener chat</title><link rel=stylesheet href=/app.css></head><body>
<aside><button id=new>New chat</button><ul id=list></ul></aside>
<main><div id=banner></div><div id=log></div><div id=cards></div>
<form id=form><textarea id=text rows=3 maxlength=8000 placeholder="Ask about your notes, or tell me what to change"></textarea>
<div><button id=send>Send</button> <button id=stop type=button>Stop</button> <span id=meta></span></div></form></main>
<script src=/app.js></script></body></html>"""

CSS = """body{margin:0;display:flex;height:100vh;font:15px/1.45 system-ui,sans-serif;color:#222}aside{width:230px;border-right:1px solid #ddd;padding:10px;overflow:auto}
main{flex:1;display:flex;flex-direction:column;padding:10px;min-width:0}#log{flex:1;overflow:auto}ul{list-style:none;padding:0}li{padding:6px;cursor:pointer;border-radius:4px}
li:hover,li.on{background:#eee}.m{margin:8px 0;padding:8px 10px;border-radius:6px;white-space:pre-wrap}.user{background:#e8f0fe}.assistant{background:#f6f6f6}
.gardener{background:#fff8e1;font-size:13px}.tools{font-size:12px;color:#666}.card{border:1px solid #bbb;border-radius:6px;padding:8px;margin:8px 0}
.card pre{max-height:260px;overflow:auto;background:#f3f3f3;padding:6px;font-size:12px;white-space:pre-wrap}textarea{width:100%;box-sizing:border-box}
#banner{color:#b00}#meta{color:#666;font-size:12px}button{padding:5px 12px}"""

JS = r"""(()=>{const tok=document.querySelector('meta[name=chat-token]').content;let cur=null,busy=false;
const $=id=>document.getElementById(id);
async function api(path,body){const o={headers:{'X-Chat-Token':tok}};if(body!==undefined){o.method='POST';o.headers['Content-Type']='application/json';o.body=JSON.stringify(body)}
const r=await fetch(path,o);const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
async function list(){const j=await api('/api/conversations');const ul=$('list');ul.replaceChildren();
for(const c of j.conversations){const li=el('li',c.id===cur?'on':'',c.title);li.onclick=()=>{cur=c.id;refresh();list()};ul.append(li)}}
async function refresh(){if(!cur)return;const j=await api('/api/conversations/'+cur);const log=$('log');log.replaceChildren();
for(const m of j.messages){if(!m.text&&!(m.tools&&m.tools.length))continue;const d=el('div','m '+m.role,m.text);
if(m.tools&&m.tools.length)d.append(el('div','tools','used: '+m.tools.join(', ')));log.append(d)}
log.scrollTop=log.scrollHeight;const cards=$('cards');cards.replaceChildren();
for(const p of j.pending){const c=el('div','card');c.append(el('b','',(p.memory?'Remember: ':'')+p.op+' '+p.path),el('pre','',p.diff));
const ok=el('button','','Approve'),no=el('button','','Decline');
const go=async a=>{ok.disabled=no.disabled=true;try{await api('/api/conversations/'+cur+'/decide',{approval_id:p.id,digest:p.digest,accept:a})}catch(e){$('banner').textContent=e.message}refresh()};
ok.onclick=()=>go(true);no.onclick=()=>go(false);c.append(ok,' ',no);cards.append(c)}
const s=j.state;busy=!!s&&s.status==='thinking';$('meta').textContent=s?(busy?'thinking… ':'')+'tokens '+s.tokens_used+'/'+s.token_budget+' · '+s.workflow_id:'';
$('banner').textContent=s&&s.last_error?'Stopped: '+s.last_error:''}
$('new').onclick=async()=>{try{const j=await api('/api/conversations',{});cur=j.id;await list();refresh()}catch(e){$('banner').textContent=e.message}};
$('form').onsubmit=async e=>{e.preventDefault();const t=$('text').value.trim();if(!t)return;if(!cur){try{cur=(await api('/api/conversations',{})).id}catch(x){$('banner').textContent=x.message;return}}
$('text').value='';try{await api('/api/conversations/'+cur+'/messages',{text:t});$('banner').textContent=''}catch(x){$('banner').textContent=x.message}refresh();list()};
$('stop').onclick=()=>cur&&api('/api/conversations/'+cur+'/cancel',{}).then(refresh);
$('text').addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.metaKey||e.ctrlKey))$('form').requestSubmit()});
list();setInterval(()=>{if(cur&&busy)refresh()},1000);setInterval(()=>{if(cur&&!busy)refresh()},4000)})();"""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
