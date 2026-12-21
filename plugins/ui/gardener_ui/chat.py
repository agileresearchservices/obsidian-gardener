"""The Chat tab of the one UI: Claude searches the vault and proposes changes you approve. The conversation is a Temporal workflow
(gardener/chat_flow.py, run by the worker); this module is the page's small API over it.

The rest of the UI only reads. These endpoints (under /api/chat/) are the one place the UI can start a change, so they are held to more:
the Host check of every request, a per-process token that only the page serves, and for writes the page's own Origin and a JSON body. A
change is written only after the person approves the exact diff, and `gardener undo` reverses it. Model text is only put on the page as text."""
from __future__ import annotations
import asyncio, json, os, queue, secrets, time, urllib.request, uuid
from pathlib import Path
from gardener import chat_store
from gardener.paths import TEMPORAL_UI
from gardener.settings import claude_allowed

SPEECH_URL = os.environ.get("GARDENER_SPEECH_URL", "http://127.0.0.1:8767")     # the `speech` plugin's local voice, if it is installed
READ_TOOLS = ("read_note", "search_notes", "backlinks", "list_tags")


class Chat:
    def __init__(self, app) -> None:
        self.app = app                                   # the UI's App: home, temporal(), loop
        self.token = secrets.token_urlsafe(32)

    @property
    def home(self) -> Path:
        return self.app.home

    def _input(self, convo: str):
        from gardener.chat_flow import make_input
        return make_input(str(self.home), convo)

    def _ensure(self, convo: str) -> None:
        """Make sure the conversation's workflow is running (it ends after 30 idle minutes; the transcript stays)."""
        from gardener.chat_flow import ChatWorkflow
        from gardener.workflows import SLOW_QUEUE
        from temporalio.common import WorkflowIDConflictPolicy

        async def go(c):
            await c.start_workflow(ChatWorkflow.run, self._input(convo), id=convo, task_queue=SLOW_QUEUE,
                                   id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING)
        self.app.temporal(go)

    def new(self) -> dict:
        if not claude_allowed(self.home):
            raise PermissionError('Claude is turned off in Gardener\'s config.json ("claude": false), so the chat is off. Run `gardener setup` to change it.')
        convo = f"chat-{uuid.uuid4()}"
        self._ensure(convo)
        return {"id": convo}

    def conversations(self) -> dict:
        return {"conversations": chat_store.conversations(self.home)}

    def conversation(self, convo: str) -> dict:
        from gardener.chat_flow import ChatWorkflow

        async def go(c):
            return await c.get_workflow_handle(convo).query(ChatWorkflow.state)
        state, pending = None, []
        try:
            s = self.app.temporal(go, 10)
            state = {"status": s.status, "queued": s.queued, "tokens_used": s.tokens_used, "token_budget": s.token_budget, "turns": s.turns,
                     "last_error": s.last_error, "timeline": s.timeline}
            for p in s.pending:
                data = chat_store.load_proposal(self.home, convo, p.id) or {}
                pending.append({"id": p.id, "op": p.op, "path": p.path, "digest": p.digest, "diff": data.get("diff", ""), "memory": bool(data.get("memory"))})
        except Exception:  # noqa: BLE001 - not running (idle timeout), or Temporal is down: the transcript still shows
            pass
        shown, read, searched, web = [], [], [], []
        for m in chat_store.load(self.home, convo):
            c = m["content"]
            if isinstance(c, str):
                shown.append({"role": "gardener" if c.startswith("[Gardener]") else m["role"], "text": c})
                if not c.startswith("[Gardener]"):
                    read, searched, web = [], [], []     # the context panel shows the latest turn
            elif m["role"] == "assistant":
                shown.append({"role": "assistant", "text": "".join(b.get("text", "") for b in c if b.get("type") == "text"),
                              "tools": [b["name"] for b in c if b.get("type") in ("tool_use", "server_tool_use")]})
                for b in c:
                    if b.get("type") == "server_tool_use" and isinstance(b.get("input"), dict):
                        web.append(str(b["input"].get("query") or b["input"].get("url") or "")[:200])
                    if b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
                        if b["name"] == "read_note" and b["input"].get("path"):
                            read.append(str(b["input"]["path"]))
                        elif b["name"] == "search_notes":
                            searched.append(str(b["input"].get("query", "")))
        return {"id": convo, "messages": shown, "state": state, "pending": pending, "temporal_url": f"{TEMPORAL_UI}/namespaces/default/workflows/{convo}",
                "context": {"read": read[-12:], "searched": searched[-8:], "web": [w for w in web if w][-8:]}}

    def send(self, convo: str, text: str) -> dict:
        from gardener.chat_flow import ChatWorkflow, SendMessage
        if not claude_allowed(self.home):
            raise PermissionError("Claude is turned off in Gardener's config.json")
        self._ensure(convo)

        async def go(c):
            return await c.get_workflow_handle(convo).execute_update(ChatWorkflow.send_message, SendMessage(text), id=str(uuid.uuid4()))
        return {"n": self.app.temporal(go)}

    def decide(self, convo: str, approval: str, digest: str, accept: bool) -> dict:
        from gardener.chat_flow import ChatWorkflow, Decide

        async def go(c):
            return await c.get_workflow_handle(convo).execute_update(ChatWorkflow.decide, Decide(approval, digest, accept), id=str(uuid.uuid4()))
        return {"result": self.app.temporal(go, 360)}

    def speech_ready(self) -> dict:
        """Whether the local Kokoro voice is up (asked at most every 10 seconds); the page then speaks with it, else with the browser's voice."""
        if time.time() - getattr(self, "_speech_at", 0) > 10:
            self._speech_at = time.time()
            try:
                with urllib.request.urlopen(f"{SPEECH_URL}/health", timeout=1) as r:
                    self._speech = bool(json.load(r).get("ready"))
            except (OSError, ValueError):
                self._speech = False
        return {"speech": self._speech}

    def speak(self, text: str) -> bytes:
        """The voice's WAV for a short piece of the reply (local: the text goes to 127.0.0.1 only)."""
        req = urllib.request.Request(f"{SPEECH_URL}/speak", json.dumps({"text": text[:1000]}).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read(20_000_000)
        except OSError as e:
            raise RuntimeError("the local voice did not answer") from e

    def cancel(self, convo: str) -> dict:
        from gardener.chat_flow import ChatWorkflow

        async def go(c):
            await c.get_workflow_handle(convo).signal(ChatWorkflow.cancel_turn)
        self.app.temporal(go)
        return {"ok": True}

    def subscribe(self, convo: str, out: "queue.Queue") -> "asyncio.Future":
        """Feed the conversation's Workflow Stream into `out` (dicts; {"k": "closed"} at the end) from now on. Cancel the returned future to stop."""
        from gardener.chat_activities import ChatEvent
        from temporalio.contrib.workflow_streams import WorkflowStreamClient

        async def go():
            try:
                client = self.app.client
                if client is None:
                    from temporalio.client import Client
                    client = self.app.client = await asyncio.wait_for(Client.connect(self.app.address), 5)
                stream = WorkflowStreamClient.create(client, convo)
                async for item in stream.subscribe(["events"], from_offset=await stream.get_offset(), result_type=ChatEvent):
                    e = item.data
                    out.put({"k": e.k, "t": e.t, "path": e.path, "id": e.id})
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the workflow ended, or Temporal went away: the page falls back to polling
                pass
            out.put({"k": "closed"})
        return asyncio.run_coroutine_threadsafe(go(), self.app.loop)


PAGE_BODY = """<div class=chat><aside><button id=new>New chat</button><ul id=list></ul></aside>
<section><div id=banner class=bad></div><div id=log></div><div id=cards></div>
<form id=form><textarea id=text rows=3 maxlength=8000 placeholder="Ask about your notes, or tell me what to change (Cmd-Enter sends)"></textarea>
<div><button id=send>Send</button> <button id=stop type=button class=ghost>Stop</button> <button id=talk type=button class=ghost hidden>Talk</button>
<label class="small muted" id=speakl hidden><input type=checkbox id=speak> Speak replies</label> <button type=button id=testv class=ghost hidden>Test voice</button> <span id=vnote class="small bad"></span> <span id=meta class="muted small"></span></div>
<div id=voice class="muted small" hidden>Talk types what you say into the box; you press Send. It uses your browser's speech recognition: Chrome sends the audio to Google, Safari can keep it on this computer. Speak replies uses <span id=vkind>voices on this computer</span>; the text is spoken on this computer and sent nowhere.</div></form></section>
<aside class=ctx><h4>Context</h4><div id=ctx class="small muted">Nothing read yet.</div><h4>Temporal</h4><div id=tmp class="small muted"></div></aside></div>"""

CSS = """
.chat{display:grid;grid-template-columns:200px 1fr 230px;gap:20px;height:calc(100vh - 110px)}.chat aside{overflow:auto}.chat section{display:flex;flex-direction:column;min-width:0}
.chat ul{list-style:none;padding:0;margin:8px 0}.chat li{padding:6px 8px;cursor:pointer;border-radius:6px;font-size:14px}.chat li:hover,.chat li.on{background:var(--soft)}
#log{flex:1;overflow:auto}.m{margin:8px 0;padding:8px 12px;border-radius:8px;white-space:pre-wrap}.m.user{background:var(--soft)}.m.assistant{border:1px solid var(--line);white-space:normal}.m p{margin:0 0 .6em}.m p:last-child{margin-bottom:0}.m ul,.m ol{margin:.3em 0 .6em;padding-left:1.4em}.m .h{font-weight:600;margin:.4em 0 .2em}.m code{background:var(--soft);padding:0 4px;border-radius:4px}.m pre{background:var(--soft);padding:8px;border-radius:6px;overflow:auto;white-space:pre-wrap}
.m.gardener{font-size:13px;color:var(--warn)}.tools{font-size:12px;color:var(--muted)}.card{border:1px solid var(--line);border-radius:8px;padding:10px;margin:8px 0}
.card pre{max-height:260px;overflow:auto;background:var(--soft);padding:8px;font-size:12px;white-space:pre-wrap;border-radius:6px}
#form textarea{width:100%;padding:8px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;font:inherit}
button.ghost{background:transparent;color:var(--accent)}.ctx h4{margin:12px 0 4px;font-size:12px;color:var(--muted);text-transform:uppercase}
.ctx div{overflow-wrap:anywhere}@media (max-width:900px){.chat{grid-template-columns:1fr;height:auto}}
"""

JS = r"""(()=>{const tok=document.querySelector('meta[name=chat-token]').content;let cur=null,busy=false,live=null,ctl=null,retry=0,said='';
const $=id=>document.getElementById(id);
async function api(path,body){const o={headers:{'X-Chat-Token':tok}};if(body!==undefined){o.method='POST';o.headers['Content-Type']='application/json';o.body=JSON.stringify(body)}
const r=await fetch(path,o);const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
async function list(){const j=await api('/api/chat/conversations');const ul=$('list');ul.replaceChildren();
for(const c of j.conversations){const li=el('li',c.id===cur?'on':'',c.title);li.onclick=()=>open(c.id);ul.append(li)}}
function open(id){cur=id;retry=0;live=null;if(ctl)ctl.abort();refresh();list();stream()}
async function stream(){const id=cur;ctl=new AbortController();
try{const r=await fetch('/api/chat/conversations/'+id+'/stream',{headers:{'X-Chat-Token':tok},signal:ctl.signal});const rd=r.body.getReader(),dec=new TextDecoder();let buf='';
for(;;){const {done,value}=await rd.read();if(done)break;buf+=dec.decode(value,{stream:true});let i;
while((i=buf.indexOf('\n\n'))>=0){const line=buf.slice(0,i);buf=buf.slice(i+2);if(!line.startsWith('data: '))continue;retry=0;const e=JSON.parse(line.slice(6));onEvent(e)}}}catch(x){}
if(cur===id)setTimeout(()=>{if(cur===id&&!document.hidden)stream()},retry=Math.min(30000,(retry||3000)*2))}
/* the reply is shown with a few markdown marks (bold, italic, code, lists, headings): built as page nodes, never as HTML, and no links or images are made from model text */
function inl(t){const f=document.createDocumentFragment();t.split(/(`[^`]+`|\*\*[^*]+\*\*|\*[^*\s][^*]*\*)/).forEach((x,i)=>{if(!x)return;if(i%2===0)f.append(x);else if(x[0]==='`')f.append(el('code','',x.slice(1,-1)));else if(x.startsWith('**'))f.append(el('strong','',x.slice(2,-2)));else f.append(el('em','',x.slice(1,-1)))});return f}
function md(t){const out=document.createDocumentFragment();let list=null,para=null,code=null;
const end=()=>{list=null;para=null};
for(const line of t.split('\n')){
if(code){if(/^\s*```/.test(line)){out.append(code);code=null}else code.textContent+=(code.textContent?'\n':'')+line;continue}
if(/^\s*```/.test(line)){end();code=el('pre');continue}
if(!line.trim()){end();continue}
let m;
if(m=line.match(/^\s*(?:[-*•]|\d+[.)])\s+(.*)$/)){const ord=/^\s*\d/.test(line);if(!list||list.tagName!==(ord?'OL':'UL')){list=el(ord?'ol':'ul');out.append(list)}para=null;const li=el('li');li.append(inl(m[1]));list.append(li);continue}
if(m=line.match(/^#{1,6}\s+(.*)$/)){end();const h=el('div','h');h.append(inl(m[1]));out.append(h);continue}
list=null;if(!para){para=el('p');out.append(para)}else para.append(document.createElement('br'));para.append(inl(line))}
if(code)out.append(code);return out}
function show(d,t){d.replaceChildren(md(t))}
function onEvent(e){if(e.k==='text'){if(!live){live=el('div','m assistant');$('log').append(live)}said+=e.t;show(live,said);$('log').scrollTop=$('log').scrollHeight}
else{if(e.k==='status'&&e.t==='idle'){if(said)say(said);said=''}if(e.t==='retrying')said='';live=null;refresh()}}
/* voice: both off until the person turns them on; only the model's reply text is ever spoken (never approvals, notes or tool output), and nothing is sent without Send */
const SR=window.SpeechRecognition||window.webkitSpeechRecognition,TTS=window.speechSynthesis;let rec=null;
let kok=false,gen=0,audio=null;
function halt(){gen++;if(audio){audio.pause();audio=null}if(TTS)TTS.cancel()}
function chunks(t){const out=[];let cur='';for(const x of t.replace(/\s+/g,' ').match(/[^.!?]+[.!?]*\s*/g)||[t]){if(cur&&(cur+x).length>300){out.push(cur);cur=''}cur+=x}if(cur)out.push(cur);return out.slice(0,12)}
async function piece(t){const r=await fetch('/api/chat/speak',{method:'POST',headers:{'X-Chat-Token':tok,'Content-Type':'application/json'},body:JSON.stringify({text:t})});if(!r.ok)throw new Error(r.status);return URL.createObjectURL(await r.blob())}
function browserSay(t){if(TTS)TTS.speak(new SpeechSynthesisUtterance(t.slice(0,4000)))}
async function say(t,force){if(!force&&!$('speak').checked)return;halt();$('vnote').textContent='';const my=gen,parts=chunks(t);
if(!kok){if(!TTS){$('vnote').textContent='This browser cannot speak.';return}browserSay(t);return}
let i=0;try{let next=piece(parts[0]);for(;i<parts.length;i++){const url=await next;if(my!==gen){URL.revokeObjectURL(url);return}if(i+1<parts.length)next=piece(parts[i+1]);
const why=await new Promise(res=>{audio=new Audio(url);audio.onended=()=>{URL.revokeObjectURL(url);res('')};audio.onerror=()=>{URL.revokeObjectURL(url);res('the audio could not be played')};audio.play().catch(e=>res(e.name||'blocked'))});
if(why)throw new Error(why)}}
catch(x){if(my===gen){$('vnote').textContent='Local voice failed ('+x.message+'): using the browser voice.';browserSay(parts.slice(i).join(' '))}}}
api('/api/chat/speech').then(j=>{kok=!!j.speech;if(kok){$('testv').hidden=false;$('speakl').hidden=false;$('voice').hidden=false;$('vkind').textContent='the local Kokoro voice'}}).catch(()=>{});
$('testv').onclick=()=>say('Hello. This is how Gardener will read its replies.',true);
if(TTS){$('testv').hidden=false;$('speakl').hidden=false;$('voice').hidden=false;$('vkind').textContent='voices on this computer';$('speak').checked=localStorage.getItem('gardener-speak')==='1';
$('speak').onchange=()=>{localStorage.setItem('gardener-speak',$('speak').checked?'1':'0');if(!$('speak').checked)halt()}}
if(SR){$('talk').hidden=false;$('voice').hidden=false;$('talk').onclick=()=>{if(rec){rec.stop();return}halt();rec=new SR();rec.interimResults=false;rec.continuous=true;
rec.onresult=ev=>{let t='';for(let i=ev.resultIndex;i<ev.results.length;i++)if(ev.results[i].isFinal)t+=ev.results[i][0].transcript;if(t){const a=$('text');a.value=(a.value?a.value+' ':'')+t.trim()}};
rec.onend=()=>{rec=null;$('talk').textContent='Talk'};rec.onerror=ev=>{$('banner').textContent='Speech recognition: '+ev.error};$('talk').textContent='Stop talking';rec.start()}}
async function refresh(){if(!cur)return;let j;try{j=await api('/api/chat/conversations/'+cur)}catch(e){$('banner').textContent=e.message;return}
const log=$('log');log.replaceChildren();
for(const m of j.messages){if(!m.text&&!(m.tools&&m.tools.length))continue;const d=el('div','m '+m.role);if(m.role==='assistant')show(d,m.text||'');else d.textContent=m.text||'';
if(m.tools&&m.tools.length)d.append(el('div','tools','used: '+m.tools.join(', ')));log.append(d)}
if(live&&busy)log.append(live);log.scrollTop=log.scrollHeight;const cards=$('cards');cards.replaceChildren();
for(const p of j.pending){const c=el('div','card');c.append(el('b','',(p.memory?'Remember: ':'')+p.op+' '+p.path),el('pre','',p.diff));
const ok=el('button','','Approve'),no=el('button','ghost','Decline');
const go=async a=>{ok.disabled=no.disabled=true;try{await api('/api/chat/conversations/'+cur+'/decide',{approval_id:p.id,digest:p.digest,accept:a})}catch(e){$('banner').textContent=e.message}refresh()};
ok.onclick=()=>go(true);no.onclick=()=>go(false);c.append(ok,' ',no);cards.append(c)}
const s=j.state;busy=!!s&&s.status==='thinking';$('meta').textContent=s?(busy?'thinking… ':'')+'tokens '+s.tokens_used+'/'+s.token_budget:'';
$('banner').textContent=s&&s.last_error?'Stopped: '+s.last_error:'';
const ctx=$('ctx');ctx.replaceChildren();const cx=j.context;
if(cx.web.length)ctx.append(el('div','bad','sent to the web: '+cx.web.join(' · ')));
if(cx.read.length||cx.searched.length){if(cx.searched.length)ctx.append(el('div','','searched: '+cx.searched.join(' · ')));for(const p of cx.read)ctx.append(el('div','','read '+p));ctx.append(el('div','','These were sent to Claude.'))}else if(!cx.web.length)ctx.textContent='Nothing read yet.';
const t=$('tmp');t.replaceChildren();const a=el('a','','Open this conversation in Temporal ↗');a.href=j.temporal_url;a.target='_blank';a.rel='noopener';t.append(a);
if(s)for(const x of s.timeline.slice(-10))t.append(el('div','',x))}
$('new').onclick=async()=>{try{open((await api('/api/chat/conversations',{})).id)}catch(e){$('banner').textContent=e.message}};
$('form').onsubmit=async e=>{e.preventDefault();const t=$('text').value.trim();if(!t)return;if(!cur){try{open((await api('/api/chat/conversations',{})).id)}catch(x){$('banner').textContent=x.message;return}}
$('text').value='';halt();said='';try{await api('/api/chat/conversations/'+cur+'/messages',{text:t});$('banner').textContent=''}catch(x){$('banner').textContent=x.message}refresh();list()};
$('stop').onclick=()=>{halt();return cur&&api('/api/chat/conversations/'+cur+'/cancel',{}).then(refresh)};
$('text').addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.metaKey||e.ctrlKey))$('form').requestSubmit()});
list();setInterval(()=>{if(cur&&!document.hidden)refresh()},5000)})();"""
