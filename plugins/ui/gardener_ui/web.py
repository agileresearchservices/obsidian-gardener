"""gardener ui: the one page for Gardener: search the vault, chat with Claude about it, and watch Gardener work. Only on this computer.

  gardener ui [--port 8765] [--no-open]

Tabs: Chat (Claude searches your notes and proposes changes you approve: see chat.py), Search (hybrid keyword + meaning search over the local index, falling back to keyword only when Ollama is not running;
facets and pages), Running (jobs in progress and the workers), Schedules, Worker log, and Recent results (runs, a by-day chart
of what was applied, skipped and undone, the latest decisions and problems).

It listens on 127.0.0.1 only and answers only requests addressed to 127.0.0.1 or localhost, so other computers and web pages
cannot reach it. Every page but Chat only reads: the index and the decision log are opened read-only. Chat is the one thing that can start a
change, through its own token-guarded API, and only after you approve the exact diff. Searches are not logged; with Claude on, what you say in
Chat and the notes Claude reads go to Anthropic."""
from __future__ import annotations
import argparse, asyncio, hmac, html, json, os, queue, re, sys, threading, time, webbrowser
from collections import Counter, defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse
from gardener import chat_store
from gardener.paths import HOME, TEMPORAL_UI, temporal_address
from . import chat as chat_tab

PORT, PAGE_SIZE, POOL = 8765, 20, 200
# The page has four parts: talk to Claude about your notes (Chat), find them (Search), see what Gardener is doing and will do (Work), and check what
# it did and that it is healthy (Monitor). Work and Monitor each hold two pages.
GROUPS = (("Chat", ("/chat",)), ("Search", ("/",)), ("Work", ("/jobs", "/schedules")), ("Monitor", ("/recent", "/log")))
PAGES = {"/chat": "Chat", "/": "Search", "/jobs": "Running", "/schedules": "Schedules", "/recent": "Recent results", "/log": "Worker log"}
RUN_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\w+): (\d+) notes checked, (\d+) applied, (\d+) skipped(.*)$")
MAX_STREAMS = 8   # open live-reply streams at once (one browser page needs one)
CHAT_ROUTE = re.compile(r"^/api/chat/conversations/(chat-[0-9a-f-]{36})(?:/(messages|decide|cancel|stream))?$")
MARK_ON, MARK_OFF = "\x02", "\x03"     # around matches in snippets: never in a note, so escaping cannot break them
VIA = {"keyword": "keyword", "semantic": "meaning", "both": "both"}
e = html.escape

CSS = """
:root{--bg:#fbfaf7;--fg:#1f2328;--muted:#656d76;--line:#d8dee4;--accent:#2f6f4e;--soft:#e8f2ec;--warn:#9a6700;--bad:#cf222e}
@media (prefers-color-scheme:dark){:root{--bg:#16181c;--fg:#e6edf3;--muted:#8d96a0;--line:#30363d;--accent:#5fb98a;--soft:#1d2b24;--warn:#d29922;--bad:#f85149}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:24px;align-items:center;padding:12px 24px;border-bottom:1px solid var(--line)}
header b{font-size:17px}nav a{margin-right:4px;padding:6px 12px;border-radius:6px;color:var(--muted);text-decoration:none}
nav a.on{background:var(--soft);color:var(--accent);font-weight:600}main{padding:20px 24px;max-width:1200px}
a{color:var(--accent)}table{border-collapse:collapse;width:100%;margin:8px 0 24px}th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:13px}.muted{color:var(--muted)}.small{font-size:13px}
form.search{display:flex;gap:8px;margin-bottom:12px}form.search input[type=search]{flex:1;font-size:17px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit}
button{padding:8px 16px;border-radius:8px;border:1px solid var(--accent);background:var(--accent);color:#fff;font-size:15px;cursor:pointer}
.layout{display:grid;grid-template-columns:220px 1fr;gap:32px}.facets h3{font-size:13px;color:var(--muted);margin:16px 0 4px;text-transform:uppercase;letter-spacing:.04em}
.facets a{display:flex;justify-content:space-between;padding:2px 6px;border-radius:4px;text-decoration:none;color:inherit}.facets a:hover{background:var(--soft)}
.facets a.on{background:var(--soft);color:var(--accent);font-weight:600}.chip{display:inline-block;margin:0 6px 8px 0;padding:2px 10px;border-radius:12px;background:var(--soft);color:var(--accent);text-decoration:none;font-size:13px}
.hit{padding:12px 0;border-bottom:1px solid var(--line)}.hit a.t{font-size:17px;font-weight:600;text-decoration:none}.hit .p{color:var(--muted);font-size:13px}
.hit .s{margin-top:4px}mark{background:#fff3b0;color:#1f2328;border-radius:2px;padding:0 1px}
.badge{display:inline-block;font-size:12px;padding:0 8px;border-radius:10px;border:1px solid var(--line);color:var(--muted);margin-left:6px}
.pages a,.pages span{display:inline-block;min-width:32px;text-align:center;padding:4px 8px;margin-right:4px;border-radius:6px}.pages span.on{background:var(--accent);color:#fff}
.ok{color:var(--accent)}.warn{color:var(--warn)}.bad{color:var(--bad)}pre.log{font:13px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap;margin:0}
pre.log .run{color:var(--accent);font-weight:600}.note{padding:10px 14px;border:1px solid var(--line);border-radius:8px;margin-bottom:16px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px}.grow{flex:1}.k-applied{background:var(--accent)}.k-skipped{background:var(--muted)}.k-undone{background:var(--warn)}
nav.sub{padding:6px 24px;border-bottom:1px solid var(--line)}nav.sub a{font-size:14px;padding:3px 10px}
@media (max-width:760px){.layout{grid-template-columns:1fr}}
""" + chat_tab.CSS

JS = """
// Live tabs: fetch this page again every 5 s and swap in the #live part, unless paused or the tab is hidden.
const live = document.getElementById('live'), pause = document.getElementById('pause');
const end0 = document.querySelector('#live .end'); if (end0) end0.scrollIntoView({block: 'end'});   // the log: newest at the bottom
if (live) setInterval(async () => {
  if (document.hidden || (pause && pause.checked)) return;
  try {
    const r = await fetch(location.href, {cache: 'no-store'});
    const fresh = new DOMParser().parseFromString(await r.text(), 'text/html').getElementById('live');
    if (fresh) { live.innerHTML = fresh.innerHTML; const end = live.querySelector('.end'); if (end) end.scrollIntoView({block: 'nearest'}); }
  } catch (_) {}
}, 5000);
"""


def _page(path: str, title: str, body: str, live: bool = False, head: str = "", script: str = "/app.js") -> str:
    tabs = "".join(f'<a href="{paths[0]}"{" class=on" if path in paths else ""}>{name}</a>' for name, paths in GROUPS)
    here = next((paths for _, paths in GROUPS if path in paths), ())
    sub = ("<nav class=sub>" + "".join(f'<a href="{p}"{" class=on" if p == path else ""}>{PAGES[p]}</a>' for p in here) + "</nav>") if len(here) > 1 else ""
    pause = '<label class="small muted"><input type=checkbox id=pause> pause updates</label>' if live else ""
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{e(title)} · Gardener</title>{head}<link rel=stylesheet href=/app.css></head><body>"
            f"<header><b>Gardener</b><nav>{tabs}</nav><span class=grow></span>{pause}"
            f"<a class=small href='{TEMPORAL_UI}' target=_blank rel=noopener>Temporal UI ↗</a></header>"
            f"{sub}<main>{body}</main><script src=/app.js></script>{'<script src=' + script + '></script>' if script != '/app.js' else ''}</body></html>")


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _ago(seconds: float) -> str:
    s = int(seconds)
    return f"{s}s" if s < 90 else f"{s // 60}m" if s < 5400 else f"{s // 3600}h {s % 3600 // 60}m" if s < 172800 else f"{s // 86400}d"


def _every(seconds: float) -> str:
    s = int(seconds)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n and s % n == 0:
            return f"{s // n}{unit}"
    return f"{s}s"


def _job(workflow_id: str) -> str:
    m = re.match(r"gardener-([a-z]+)", workflow_id)
    return m.group(1) if m else workflow_id.split("-")[0]


def _status(name: str) -> str:
    cls = {"completed": "ok", "running": "ok", "failed": "bad", "terminated": "bad", "timed_out": "bad", "canceled": "warn"}.get(name, "muted")
    return f"<span class={cls}>{e(name.replace('_', ' '))}</span>"


class App:
    """What every page needs: where things are, and one Temporal client on its own event loop (pages are served from threads)."""

    def __init__(self, home: Path, address: str, ollama_url: str, embed_model: str, port: int = PORT) -> None:
        self.home, self.address, self.ollama_url, self.embed_model, self.port = home, address, ollama_url, embed_model, port
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.client = None
        self.chat = chat_tab.Chat(self)

    def temporal(self, work, timeout: float = 15):
        """Run `work(client)` on the Temporal loop. Raises when Temporal cannot be reached."""
        async def go():
            if self.client is None:
                from temporalio.client import Client
                self.client = await asyncio.wait_for(Client.connect(self.address), 5)
            return await work(self.client)
        try:
            return asyncio.run_coroutine_threadsafe(go(), self.loop).result(timeout)
        except Exception:
            self.client = None   # connect afresh next time: the server may have restarted
            raise

    def unreachable(self, err: Exception) -> str:
        return (f"<div class=note><b class=bad>Temporal is not reachable</b> at {e(self.address)} "
                f"<span class=muted>({e(type(err).__name__)})</span>. Start it with <code>gardener up</code> or "
                f"<code>gardener service install</code>. Search still works.</div>")

    def settings(self) -> dict:
        from gardener.settings import load_settings
        try:
            return load_settings(self.home)
        except Exception:  # noqa: BLE001 - a broken config.json must not take the page down
            return {}

    def log_lines(self, limit: int = 200) -> list[str]:
        """The last `limit` lines of the worker log (read from the end, so a large log costs nothing)."""
        path = self.home / "logs" / "worker.log"
        if not path.exists():
            return []
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 256 * 1024))
            return f.read().decode("utf-8", "replace").splitlines()[-limit:]

    # --- Search -------------------------------------------------------------------------------------------------------

    def search(self, qs: dict) -> str:
        from gardener.frontmatter import normalize_tag
        from gardener.query import browse, search
        from gardener.sqlite_index import SqliteIndex, ollama_embedder
        q = qs.get("q", [""])[0].strip()
        tags = [t for t in qs.get("tag", []) if t]
        folder = qs.get("folder", [""])[0]
        via = qs.get("via", [""])[0] if q else ""     # without a query nothing is "matched by" anything
        try:
            page = max(1, int(qs.get("page", ["1"])[0]))
        except ValueError:
            page = 1
        form = (f"<form class=search action=/ method=get><input type=search name=q value='{e(q)}' placeholder='Search your notes' autofocus>"
                + "".join(f"<input type=hidden name=tag value='{e(t)}'>" for t in tags)
                + (f"<input type=hidden name=folder value='{e(folder)}'>" if folder else "") + "<button>Search</button></form>")
        db = self.home / "index.db"
        if not db.exists():
            return _page("/", "Search", form + "<p class=muted>No search index yet: it is built by the first job that runs "
                                               "(<code>gardener run tags --preview</code> builds it without changing anything).</p>")
        index = SqliteIndex(str(db), readonly=True)
        try:
            if q:
                hits, mode = search(index, q, POOL, embed=ollama_embedder(self.ollama_url, self.embed_model, timeout=15),
                                       tags=tags, folder=folder, marks=(MARK_ON, MARK_OFF))
            else:
                hits, mode = browse(index, tags, folder), ""
            tags_of = {p: {normalize_tag(t) for t in raw.split()} - {""} for p, raw in index.db.execute("select path, tags from fts")}
        finally:
            index.db.close()

        def link(**change) -> str:
            args = {"q": q, "tag": tags, "folder": folder, "via": via, **change}
            return "/?" + urlencode({k: v for k, v in args.items() if v and k != "page" or (k == "page" and v != 1)}, doseq=True)

        def with_parents(ts: set[str]) -> set[str]:
            return {"/".join(t.split("/")[:i]) for t in ts for i in range(1, t.count("/") + 2)}

        tag_n = Counter(t for h in hits for t in with_parents(tags_of.get(h.path, set())) if t not in tags)
        folder_n = Counter(h.path.split("/", 1)[0] if "/" in h.path else "." for h in hits)
        via_n = Counter(h.via for h in hits if h.via)
        shown = [h for h in hits if not via or h.via == via]
        pages = max(1, -(-len(shown) // PAGE_SIZE))
        page = min(page, pages)

        def facet(title: str, counts: Counter, key: str, current: str, label=lambda v: v, top: int = 15) -> str:
            if not counts:
                return ""
            rows = "".join(f'<a href="{e(link(**{key: "" if v == current else v, "page": 1}))}"{" class=on" if v == current else ""}>'
                           f"<span>{e(label(v))}</span><span class=muted>{n}</span></a>" for v, n in counts.most_common(top))
            return f"<h3>{title}</h3>{rows}"

        tag_rows = "".join(f'<a href="{e(link(tag=[*tags, t], page=1))}"><span>#{e(t)}</span><span class=muted>{n}</span></a>'
                           for t, n in tag_n.most_common(15))
        facets = ((f"<h3>Tags</h3>{tag_rows}" if tag_rows else "")
                  + facet("Folder", folder_n, "folder", folder, lambda v: "(vault root)" if v == "." else v + "/")
                  + facet("Matched by", via_n, "via", via, lambda v: VIA.get(v, v)))
        chips = "".join(f'<a class=chip href="{e(link(tag=[x for x in tags if x != t], page=1))}">#{e(t)} ×</a>' for t in tags)
        if folder:
            chips += f'<a class=chip href="{e(link(folder="", page=1))}">{e("(vault root)" if folder == "." else folder + "/")} ×</a>'
        if via:
            chips += f'<a class=chip href="{e(link(via="", page=1))}">matched by {e(VIA.get(via, via))} ×</a>'
        how = ("" if not q else "keyword and meaning" if mode == "hybrid" else
               f"keyword only <span class=muted>({e(mode.removeprefix('keyword: '))}; start Ollama to search by meaning too)</span>")
        vault = Path(self.settings().get("vault", "")).name
        results = []
        for h in shown[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]:
            href = f"obsidian://open?vault={quote(vault)}&file={quote(h.path.removesuffix('.md'))}" if vault else "#"
            snippet = e(h.snippet).replace(MARK_ON, "<mark>").replace(MARK_OFF, "</mark>")
            badges = f"<span class=badge>{VIA.get(h.via, h.via)}</span><span class=badge>{h.score:.2f}</span>" if h.via else ""
            results.append(f"<div class=hit><a class=t href='{e(href)}'>{e(h.title)}</a>{badges}<div class=p>{e(h.path)}</div>"
                           + (f"<div class=s>{snippet}</div>" if snippet else "") + "</div>")
        nav = ""
        if pages > 1:
            nums = sorted({1, pages, *range(max(1, page - 2), min(pages, page + 2) + 1)})
            parts, last = [], 0
            for n in nums:
                if n - last > 1:
                    parts.append("<span class=muted>…</span>")
                parts.append(f"<span class=on>{n}</span>" if n == page else f'<a href="{e(link(page=n))}">{n}</a>')
                last = n
            prev = f'<a href="{e(link(page=page - 1))}">‹ Prev</a>' if page > 1 else ""
            nxt = f'<a href="{e(link(page=page + 1))}">Next ›</a>' if page < pages else ""
            nav = f"<div class=pages>{prev}{''.join(parts)}{nxt}</div>"
        more = f" (showing the best {POOL})" if q and len(hits) >= POOL else ""
        noun = "result" if q else "note"
        searched = f" · searched by {how}" if q else ""
        summary = (f"<p class='small muted'>{len(shown)} {noun}{'s' * (len(shown) != 1)}{more} · page {page} of {pages}{searched}</p>"
                   if shown else "<p>No notes match." + (f" <span class='small muted'>Searched by {how}.</span>" if q else "") + "</p>")
        body = form + chips + f"<div class=layout><aside class=facets>{facets}</aside><section>{summary}{''.join(results)}{nav}</section></div>"
        return _page("/", f"{q} – Search" if q else "Search", body)

    # --- Observability --------------------------------------------------------------------------------------------------

    def jobs(self, qs: dict) -> str:
        from gardener import preflight
        from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE

        async def work(c):
            running = [wf async for wf in c.list_workflows('ExecutionStatus="Running"', limit=100)]
            checks = await preflight.check_temporal(self.address, [SLOW_QUEUE, WRITE_QUEUE, LLM_QUEUE], client=c)
            return running, checks
        try:
            running, checks = self.temporal(work)
        except Exception as err:  # noqa: BLE001
            return _page("/jobs", "Running", self.unreachable(err))
        now = time.time()
        workers = " · ".join(f"<span class={'ok' if ch.level == preflight.OK else 'bad'}>{e(ch.name.removeprefix('worker:'))}: "
                             f"{e(ch.detail)}</span>" for ch in checks if ch.name.startswith("worker:"))
        rows = "".join(f"<tr><td>{e(_job(wf.id))}</td><td><a href='{TEMPORAL_UI}/namespaces/default/workflows/{quote(wf.id)}/{quote(wf.run_id)}' "
                       f"target=_blank rel=noopener>{e(wf.id)}</a></td><td>{e(wf.workflow_type)}</td>"
                       f"<td>{_ago(now - wf.start_time.timestamp()) if wf.start_time else '?'}</td><td>{e(wf.task_queue)}</td></tr>"
                       for wf in running)
        table = (f"<table><tr><th>Job</th><th>Run</th><th>Type</th><th>Running for</th><th>Queue</th></tr>{rows}</table>" if running
                 else "<p class=muted>Nothing is running right now. Scheduled jobs appear here while they work.</p>")
        body = (f"<div id=live><p class=small>Workers: {workers or '<span class=bad>none</span>'}</p>{table}"
                f"<p class='small muted'>Updated {datetime.now():%H:%M:%S}; refreshes every 5 seconds.</p></div>")
        return _page("/jobs", "Running", body, live=True)

    def schedules(self, qs: dict) -> str:
        async def work(c):
            out = []
            async for s in await c.list_schedules():
                if not s.id.startswith("gardener-"):
                    continue
                d = await c.get_schedule_handle(s.id).describe()
                last = d.info.recent_actions[-1] if d.info.recent_actions else None
                result = None
                if last is not None and getattr(last.action, "workflow_id", None):
                    try:
                        result = (await c.get_workflow_handle(last.action.workflow_id).describe()).status
                    except Exception:  # noqa: BLE001 - history already removed
                        result = None
                out.append((d, last, result))
            return sorted(out, key=lambda x: x[0].id)
        try:
            rows = self.temporal(work)
        except Exception as err:  # noqa: BLE001
            return _page("/schedules", "Schedules", self.unreachable(err))
        now = time.time()

        def every(d) -> str:
            spec = d.schedule.spec
            parts = [f"every {_every(i.every.total_seconds())}" for i in spec.intervals] + list(spec.cron_expressions or [])
            return ", ".join(parts) or "?"
        trs = []
        for d, last, result in rows:
            paused = d.schedule.state.paused
            nxt = d.info.next_action_times[0].timestamp() if d.info.next_action_times and not paused else None
            trs.append(f"<tr><td>{e(d.id.removeprefix('gardener-'))}</td><td>{'<span class=warn>paused</span>' if paused else '<span class=ok>on</span>'}</td>"
                       f"<td>{e(every(d))}</td><td>{f'in {_ago(nxt - now)}' if nxt else '—'}</td>"
                       f"<td>{f'{_ago(now - last.started_at.timestamp())} ago' if last else 'never'}</td>"
                       f"<td>{_status(result.name.lower()) if result else '—'}</td><td>{d.info.num_actions}</td></tr>")
        table = ("<table><tr><th>Job</th><th>State</th><th>Runs</th><th>Next</th><th>Last</th><th>Last result</th><th>Total runs</th></tr>"
                 + "".join(trs) + "</table>") if trs else "<p class=muted>No schedules yet: <code>gardener schedule install</code>.</p>"
        body = (f"<div id=live>{table}<p class='small muted'>Change them with <code>gardener schedule enable|disable &lt;name&gt;</code>. "
                f"Updated {datetime.now():%H:%M:%S}.</p></div>")
        return _page("/schedules", "Schedules", body, live=True)

    def log(self, qs: dict) -> str:
        want = qs.get("filter", [""])[0]
        lines = [ln for ln in self.log_lines(400) if want.lower() in ln.lower()][-200:]
        text = "\n".join(f"<span class=run>{e(ln)}</span>" if RUN_LINE.match(ln) else e(ln) for ln in lines)
        form = (f"<form class=search method=get action=/log><input type=search name=filter value='{e(want)}' placeholder='Filter the log'>"
                f"<button>Filter</button></form>")
        path = self.home / "logs" / "worker.log"
        empty = f"<p class=muted>{'No lines match.' if want else f'Nothing logged yet in {e(str(path))}.'}</p>"
        body = (form + f"<div id=live><p class='small muted'>{e(str(path))}: last {len(lines)} line(s); one line per finished run is "
                f"highlighted. Updated {datetime.now():%H:%M:%S}.</p>" + (f"<pre class=log>{text}</pre>" if lines else empty)
                + "<span class=end></span></div>")
        return _page("/log", "Worker log", body, live=True)

    def recent(self, qs: dict) -> str:
        from gardener.decisions import DecisionStore
        now = time.time()
        try:
            runs = self.temporal(lambda c: _collect(c.list_workflows('WorkflowType="ReorgPlanWorkflow" AND ExecutionStatus!="Running"', limit=50)))
            runs_html = self.runs_table(runs)
        except Exception as err:  # noqa: BLE001
            runs_html = self.unreachable(err)
        state = self.home / "state.db"
        rows, events = [], []
        if state.exists():
            store = DecisionStore(str(state), readonly=True)
            try:
                rows = store.audit(now - 14 * 86400, ("auto", "approved", "suppressed", "undone"))
                events = store.events(now - 7 * 86400)[:20]
            finally:
                store.db.close()
        names = {"auto": "applied", "approved": "applied", "suppressed": "skipped", "undone": "undone"}
        decisions = "".join(f"<tr><td class=small>{_when(ts)}</td><td>{names.get(d, d)}</td><td>{e(a)}</td>"
                            f"<td>{'' if c is None else f'{c:.2f}'}</td><td>{e(t or k)}</td></tr>" for ts, d, a, t, c, k in rows[:50])
        problems = "".join(f"<tr><td class=small>{_when(ts)}</td><td>{e(text)}</td></tr>" for ts, text in events)
        body = (f"<div id=live><h2>What changed, by day</h2>{_chart(rows, now)}<h2>Latest runs</h2>{runs_html}"
                f"<h2>Latest decisions</h2>" + (f"<table><tr><th>When</th><th>Outcome</th><th>Action</th><th>Conf.</th><th>Note</th></tr>{decisions}</table>"
                                               if decisions else "<p class=muted>Nothing decided in the last 14 days.</p>")
                + ("<h2>Problems (last 7 days)</h2><table>" + problems + "</table>" if problems else "")
                + f"<p class='small muted'>Undo a batch with <code>gardener undo --list</code>. Updated {datetime.now():%H:%M:%S}.</p></div>")
        return _page("/recent", "Recent results", body, live=True)

    def runs_table(self, runs) -> str:
        if not runs:
            return "<p class=muted>No finished runs yet.</p>"
        logged = defaultdict(list)                 # job -> [(time, counts)] from the one-line-per-run summaries
        for ln in self.log_lines(2000):
            m = RUN_LINE.match(ln)
            if m:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
                logged[m.group(2)].append((ts, f"{m.group(3)} checked, {m.group(4)} applied, {m.group(5)} skipped{m.group(6)}"))
        trs = []
        for wf in runs:
            start = wf.start_time.timestamp() if wf.start_time else 0
            end = wf.close_time.timestamp() if wf.close_time else start
            counts = next((c for ts, c in logged.get(_job(wf.id), []) if start - 1 <= ts <= end + 2), "")
            status = wf.status.name.lower() if wf.status else "?"
            trs.append(f"<tr><td class=small>{_when(start)}</td><td>{e(_job(wf.id))}</td><td>{_status(status)}</td>"
                       f"<td>{_ago(end - start)}</td><td class=small>{e(counts) or '<span class=muted>—</span>'}</td>"
                       f"<td><a class=small href='{TEMPORAL_UI}/namespaces/default/workflows/{quote(wf.id)}/{quote(wf.run_id)}' target=_blank rel=noopener>history ↗</a></td></tr>")
        return "<table><tr><th>Started</th><th>Job</th><th>Result</th><th>Took</th><th>Notes</th><th></th></tr>" + "".join(trs) + "</table>"


async def _collect(aiter) -> list:
    return [x async for x in aiter]


def _chart(rows, now: float, days: int = 14) -> str:
    """Stacked bars per day: applied, skipped, undone. Inline SVG, no script."""
    kinds = (("applied", "var(--accent)"), ("skipped", "var(--muted)"), ("undone", "var(--warn)"))
    names = {"auto": "applied", "approved": "applied", "suppressed": "skipped", "undone": "undone"}
    today = datetime.fromtimestamp(now).date()
    per = defaultdict(Counter)
    for ts, d, *_ in rows:
        per[(today - datetime.fromtimestamp(ts).date()).days][names.get(d, d)] += 1
    if not per:
        return "<p class=muted>Nothing applied, skipped or undone in the last 14 days.</p>"
    top = max(sum(c.values()) for c in per.values()) or 1
    w, h, bar = 760, 160, 760 // days
    bars = []
    for i in range(days):
        back = days - 1 - i
        y, c = h, per.get(back, Counter())
        day = today.fromordinal(today.toordinal() - back)
        for kind, color in kinds:
            if c[kind]:
                bh = max(2, round(c[kind] / top * (h - 10)))
                y -= bh
                bars.append(f"<rect x={i * bar + 4} y={y} width={bar - 8} height={bh} fill='{color}'><title>{day:%b %d}: {c[kind]} {kind}</title></rect>")
        bars.append(f"<text x={i * bar + bar / 2} y={h + 16} text-anchor=middle font-size=11 fill='var(--muted)'>{day:%d}</text>")
    legend = "".join(f"<i class=k-{kind}></i>{kind}" for kind, _ in kinds)   # classes, not style=: the page's CSP blocks inline styles
    return (f"<div class='legend small muted'>{legend} · tallest bar = {top}</div>"
            f"<svg viewBox='0 0 {w} {h + 22}' width=100% role=img aria-label='Decisions per day, last {days} days'>{''.join(bars)}</svg>")


class Handler(BaseHTTPRequestHandler):
    streams = 0
    stream_lock = threading.Lock()

    app: App
    server_version = "gardener"

    def log_message(self, *args) -> None:   # never log requests: a search term can be as private as a note
        pass

    def _send(self, code: int, body: str | bytes, kind: str = "text/html; charset=utf-8") -> None:
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(data)

    # --- every request: this computer's Host header only (a page on another site reaching us through DNS rebinding gets nothing) ---

    def _host_ok(self) -> bool:
        port = self.app.port
        if self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return True
        self._send(403, "forbidden", "text/plain")
        return False

    def _api_ok(self, write: bool) -> bool:
        """The chat API can start a change, so beyond the Host check it needs the token only the Chat page holds, and a write must also come from
        this page's own Origin and say it is JSON (a form on another site can send neither)."""
        if not hmac.compare_digest(self.headers.get("X-Chat-Token", ""), self.app.chat.token):
            self._send(403, json.dumps({"error": "missing or wrong token: reload the page"}), "application/json")
            return False
        if write:
            own = tuple(f"http://{h}:{self.app.port}" for h in ("127.0.0.1", "localhost"))
            if self.headers.get("Origin", "") not in own:
                self._send(403, json.dumps({"error": "wrong origin"}), "application/json")
                return False
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._send(415, json.dumps({"error": "send JSON"}), "application/json")
                return False
        return True

    def do_GET(self) -> None:
        if not self._host_ok():
            return
        url = urlparse(self.path)
        if url.path.startswith("/api/chat/"):
            return self._chat_get(url.path) if self._api_ok(False) else None
        route = {"/": self.app.search, "/jobs": self.app.jobs, "/schedules": self.app.schedules, "/log": self.app.log,
                 "/recent": self.app.recent}.get(url.path)
        if url.path == "/app.css":
            return self._send(200, CSS, "text/css; charset=utf-8")
        if url.path == "/app.js":
            return self._send(200, JS, "text/javascript; charset=utf-8")
        if url.path == "/chat.js":
            return self._send(200, chat_tab.JS, "text/javascript; charset=utf-8")
        if url.path == "/chat":
            return self._send(200, _page("/chat", "Chat", chat_tab.PAGE_BODY, head=f"<meta name=chat-token content=\"{self.app.chat.token}\">", script="/chat.js"))
        if route is None:
            return self._send(404, _page("", "Not found", "<p>Not found. <a href=/>Search</a></p>"))
        try:
            self._send(200, route(parse_qs(url.query)))
        except Exception as err:  # noqa: BLE001 - show it, keep serving
            self._send(500, _page(url.path, "Error", f"<p class=bad>Something went wrong: {e(type(err).__name__)}: {e(str(err))}</p>"))

    def _json(self, code: int, body: dict) -> None:
        self._send(code, json.dumps(body), "application/json")

    def _chat_get(self, path: str) -> None:
        chat = self.app.chat
        if path == "/api/chat/speech":
            return self._json(200, chat.speech_ready())
        if path == "/api/chat/conversations":
            return self._json(200, chat.conversations())
        m = CHAT_ROUTE.match(path)
        if not m or not chat_store.ID.match(m.group(1)):
            return self._send(404, "not found", "text/plain")
        if m.group(2) is None:
            return self._json(200, chat.conversation(m.group(1)))
        if m.group(2) == "stream":
            return self._stream(m.group(1))
        self._send(404, "not found", "text/plain")

    def _stream(self, convo: str) -> None:
        """Server-sent events from the conversation's Workflow Stream, until the page goes away or the workflow ends."""
        with Handler.stream_lock:
            if Handler.streams >= MAX_STREAMS:        # one page needs one; a runaway client must not pile up threads and subscriptions
                return self._json(429, {"error": "too many open streams"})
            Handler.streams += 1
        out: queue.Queue = queue.Queue()
        try:
            feed = self.app.chat.subscribe(convo, out)
        except Exception:
            with Handler.stream_lock:
                Handler.streams -= 1
            raise
        self.send_response(200)
        for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                     ("Content-Security-Policy", "default-src 'none'")):
            self.send_header(k, v)
        self.end_headers()
        try:
            while True:
                try:
                    item = out.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(b"data: " + json.dumps(item).encode() + b"\n\n")
                self.wfile.flush()
                if item["k"] == "closed":
                    return
        except OSError:
            pass   # the page went away
        finally:
            feed.cancel()
            with Handler.stream_lock:
                Handler.streams -= 1

    def do_POST(self) -> None:
        if not self._host_ok():
            return
        path = urlparse(self.path).path
        if not path.startswith("/api/chat/"):
            return self._send(405, "read-only: only GET is allowed here", "text/plain")
        if not self._api_ok(True):
            return
        chat = self.app.chat
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 20_000:
                return self._json(413, {"error": "too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "bad request"})
        try:
            if path == "/api/chat/conversations":
                return self._json(200, chat.new())
            if path == "/api/chat/speak":
                return self._send(200, chat.speak(str(body.get("text", ""))), "audio/wav")
            m = CHAT_ROUTE.match(path)
            if not m or m.group(2) not in ("messages", "decide", "cancel") or not chat_store.ID.match(m.group(1)):
                return self._send(404, "not found", "text/plain")
            convo, what = m.group(1), m.group(2)
            if what == "messages":
                return self._json(200, chat.send(convo, str(body.get("text", ""))))
            if what == "cancel":
                return self._json(200, chat.cancel(convo))
            return self._json(200, chat.decide(convo, str(body.get("approval_id", "")), str(body.get("digest", "")), body.get("accept") is True))
        except PermissionError as err:
            self._json(403, {"error": str(err)})
        except Exception as err:  # noqa: BLE001 - say what kind of thing went wrong, never more
            cause = getattr(err, "cause", None)
            why = getattr(cause, "message", "") if cause is not None else ""
            self._json(409 if why else 502, {"error": why or f"could not reach the chat ({type(err).__name__}). Is Temporal running?"})

    def _refuse(self) -> None:
        if self._host_ok():
            self._send(405, "read-only: only GET is allowed", "text/plain")

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _refuse


def serve(app: App, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gardener ui", description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-open", action="store_true", help="do not open a browser (the service uses this)")
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--address", default=temporal_address(), help="Temporal server")
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--embed-model", default="nomic-embed-text")
    a = ap.parse_args(argv)
    app = App(Path(a.home).expanduser(), a.address, a.ollama_url, a.embed_model, a.port)
    try:
        server = serve(app, a.port)
    except OSError as err:
        print(f"cannot listen on 127.0.0.1:{a.port} ({err.strerror}). Is the UI already running (the `ui` service)? "
              f"Open http://127.0.0.1:{a.port}, or pick another port with --port.", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{a.port}"
    print(f"Gardener UI at {url} (only this computer can reach it; Ctrl-C stops it)", flush=True)
    if not a.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
