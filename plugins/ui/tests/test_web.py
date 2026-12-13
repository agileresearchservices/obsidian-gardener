"""The web UI: search with facets and pages, the observability tabs, and that it is read-only and local-only."""
import shutil, threading, urllib.error, urllib.request, uuid
from contextlib import contextmanager
from pathlib import Path
import pytest
from gardener_ui import web
from gardener.models import DriftConfig
from gardener.sqlite_index import SqliteIndex
from gardener.vault import scan_vault


def _vault(tmp_path: Path) -> Path:
    v = tmp_path / "vault"
    for i in range(25):
        (v / "Projects").mkdir(parents=True, exist_ok=True)
        (v / f"Projects/Apollo {i:02}.md").write_text(f"---\ntags: [project/apollo]\n---\nApollo launch notes {i}.\n")
    (v / "People").mkdir()
    (v / "People/Ann.md").write_text("---\ntags: [person]\n---\nAnn leads the Apollo launch.\n")
    (v / "Loose.md").write_text("Apollo <script>alert(1)</script> idea.\n")
    (v / "Private").mkdir()
    (v / "Private/Pay.md").write_text("Apollo bonus 5000.\n")
    return v


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / "logs").mkdir(parents=True)
    v = _vault(tmp_path)
    (h / "config.json").write_text(f'{{"vault": "{v}", "no_llm_folders": ["Private"]}}')
    idx = SqliteIndex(str(h / "index.db"))
    idx.index_notes(scan_vault(str(v), DriftConfig().index_ignore_dirs))
    idx.db.close()
    return h


@contextmanager
def running(home: Path, address: str = "127.0.0.1:1"):
    app = web.App(home, address, "http://127.0.0.1:1", "none")
    server = web.serve(app, 0)
    app.port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield app.port
    finally:
        server.shutdown()
        server.server_close()


def get(port: int, path: str, host: str | None = None, method: str = "GET") -> tuple[int, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers={"Host": host or f"127.0.0.1:{port}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode()


def test_search_pages_facets_and_keyword_fallback(home):
    with running(home) as port:
        code, page1 = get(port, "/?q=apollo")
        assert code == 200 and "28 results" in page1 and "page 1 of 2" in page1 and "keyword only" in page1
        assert page1.count("class=hit>") == 20 and "Next ›" in page1
        assert "<mark>" in page1                                            # matches highlighted
        assert "Private/Pay.md" in get(port, "/?q=bonus")[1]               # private notes are searchable here (local only)
        _, page2 = get(port, "/?q=apollo&page=2")
        assert page2.count("class=hit>") == 8 and "‹ Prev" in page2
        assert "#project/apollo" in page1 and "#project<" in page1          # a nested tag also counts for its parent
        _, tagged = get(port, "/?q=apollo&tag=project")
        assert "25 results" in tagged and "#project ×" in tagged
        _, folder = get(port, "/?q=apollo&folder=People")
        assert "1 result " in folder and "People/Ann.md" in folder
        _, root = get(port, "/?q=apollo&folder=.")
        assert "Loose.md" in root and "1 result " in root
        _, by = get(port, "/?q=apollo&via=semantic")
        assert "No notes match" in by


def test_no_query_lists_every_note_and_facets_filter_it(home):
    with running(home) as port:
        _, first = get(port, "/")
        assert "28 notes · page 1 of 2" in first and first.count("class=hit>") == 20
        assert "searched by" not in first and "Matched by" not in first and "class=badge" not in first
        assert get(port, "/?page=2")[1].count("class=hit>") == 8
        assert "25 notes" in get(port, "/?tag=project")[1]
        _, folder = get(port, "/?folder=People")
        assert "1 note " in folder and "People/Ann.md" in folder and 'href="/?"' in folder    # removing the facet: all again
        assert "1 note " in get(port, "/?folder=.")[1]
        assert "28 notes" in get(port, "/?q=&via=semantic")[1]             # a leftover match filter cannot empty the list


def test_note_text_is_escaped_and_links_open_obsidian(home):
    with running(home) as port:
        _, page = get(port, "/?q=idea")
        assert "<script>alert" not in page and "&lt;script&gt;" in page
        assert "obsidian://open?vault=vault&amp;file=Loose" in page


def test_only_local_get_requests(home):
    with running(home) as port:
        assert get(port, "/", host="evil.example:80")[0] == 403        # DNS rebinding: wrong Host header
        assert get(port, "/", host=f"localhost:{port}")[0] == 200
        assert get(port, "/", method="POST")[0] == 405
        assert get(port, "/nope")[0] == 404


def test_tabs_without_temporal_and_the_log(home):
    (home / "logs/worker.log").write_text("registered search attributes\n2026-12-13 10:12:11 tags: 42 notes checked, 0 applied, 0 skipped\n")
    with running(home) as port:
        for path in ("/jobs", "/schedules", "/recent"):
            code, page = get(port, path)
            assert code == 200 and "Temporal is not reachable" in page, path
        _, log = get(port, "/log")
        assert "<span class=run>2026-12-13 10:12:11 tags: 42 notes checked" in log and "registered search attributes" in log
        _, filtered = get(port, "/log?filter=tags")
        assert "registered" not in filtered


def test_no_index_yet(tmp_path):
    (tmp_path / "logs").mkdir()
    with running(tmp_path) as port:
        assert "No search index yet" in get(port, "/?q=x")[1]


def test_readonly_opening_changes_nothing(home):
    before = (home / "index.db").read_bytes()
    with running(home) as port:
        get(port, "/?q=apollo")
    assert (home / "index.db").read_bytes() == before


@pytest.mark.skipif(not shutil.which("temporal"), reason="needs the Temporal CLI")
async def test_tabs_show_runs_and_schedules(home, tmp_path):
    import asyncio
    from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from datetime import timedelta
    from gardener import worker as gw
    from gardener.models import ReorgInput
    from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ReorgPlanWorkflow
    env = await WorkflowEnvironment.start_local(dev_server_existing_path=shutil.which("temporal"))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow], activities=gw.READ), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=gw.WRITE), Worker(env.client, task_queue=LLM_QUEUE, activities=gw.LLM):
            inp = ReorgInput(str(tmp_path / "vault"), mode="tags", state_path=str(home / "state.db"))
            await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=f"gardener-tags-{uuid.uuid4().hex[:6]}", task_queue=SLOW_QUEUE)
            await env.client.create_schedule("gardener-tags", Schedule(
                action=ScheduleActionStartWorkflow(ReorgPlanWorkflow.run, inp, id="gardener-tags-run", task_queue=SLOW_QUEUE),
                spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(hours=1))])))
            address = env.client.service_client.config.target_host
            with running(home, address) as port:
                recent = schedules = ""
                for _ in range(20):      # visibility is eventually consistent
                    recent = (await asyncio.to_thread(get, port, "/recent"))[1]
                    if "<td>tags</td>" in recent:
                        break
                    await asyncio.sleep(0.5)
                assert "<td>tags</td>" in recent and "completed" in recent
                schedules = (await asyncio.to_thread(get, port, "/schedules"))[1]
                assert "<td>tags</td>" in schedules and "every 1h" in schedules and "class=ok>on<" in schedules
                jobs = (await asyncio.to_thread(get, port, "/jobs"))[1]
                assert "Nothing is running" in jobs and "gardener-slow" in jobs
