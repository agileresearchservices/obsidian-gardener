"""Importing from a plugin's source, end to end on a temp vault with a fake source and a fake Claude. No network."""
import json, time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from gardener import import_cli
from gardener import activities, import_activities as ia, importing, paths, plugins
from gardener.decisions import DecisionStore
from gardener.import_flow import ImportInput, ImportWorkflow
from gardener.models import ReorgInput
from gardener.propagate import ChangeStore, detect_changes
from gardener.vault import scan_vault
from gardener.undo import batches, undo
from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ReorgPlanWorkflow

SECRET = "SPOKEN-WORDS-9731"


class Session:
    def __init__(self, notes):
        self.notes = notes

    async def list_new(self, since, seen):
        return [importing.Item(n.id, n.title, n.date, ready=not n.title.startswith("LIVE")) for n in self.notes if n.id not in seen]

    async def fetch(self, item):
        return next(n for n in self.notes if n.id == item.id)


class FakeSource:
    name, label = "fake", "fake-meetings"

    def __init__(self, notes):
        self.notes = notes

    def ready(self):
        return True

    @asynccontextmanager
    async def open(self):
        yield Session(self.notes)


class FakeClaude:
    """Answers the filing question for every meeting with `answer`."""

    def __init__(self, answer):
        self.answer, self.prompts = answer, []
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        self.prompts.append(kw["messages"][0]["content"])
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])


def note(i=1, **kw):
    return importing.StagedNote(**{"id": f"m{i}", "title": f"Planning: {i}/2", "date": "2026-12-04T18:00:00Z",
                                   "summary": "We decided things. ![[Secret]] <script>x</script> https://evil.example/p",
                                   "body": f"## Transcript\n\n{SECRET} ```dataviewjs\nalert(1)\n```", "attendees": ["Ana"],
                                   "fields": {"meeting_id": f"m{i}"}, **kw})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    vault, home = tmp_path / "vault", tmp_path / "home"
    (vault / "Projects").mkdir(parents=True)
    for n in (1, 2, 3):                                  # a tag is "existing" once three notes use it
        (vault / "Projects" / f"P{n}.md").write_text("---\ntags: [planning]\n---\nx\n")
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"plugins": ["fake"], "claude": True, "sync_check": False}))
    monkeypatch.setattr(paths, "HOME", str(home))       # where the job asks whether Claude is turned on
    notes = [note()]
    claude = FakeClaude({"folder": "Projects", "tags": ["planning", "made-up"], "confidence": 0.9})
    plugin = plugins.Plugin(name="fake", sources={"fake": FakeSource(notes)})
    monkeypatch.setattr(plugins, "load", lambda home=None: [plugin])
    monkeypatch.setattr(ia, "_claude", lambda: claude)

    # the started `links` job may ask Claude about link candidates: stand in for that too, so no test reaches the real API
    monkeypatch.setattr(activities, "_anthropic", lambda: object())
    monkeypatch.setattr(activities, "submit_link_batch", lambda client, notes, pending, model: None)
    base = ReorgInput(str(vault), git_dir=str(tmp_path / "snap.git"), state_path=str(home / "state.db"), sqlite_path=str(home / "index.db"),
                      home=str(home), llm_model="test-model", ollama_url="http://127.0.0.1:1", search_backend="local")
    return SimpleNamespace(vault=vault, home=home, base=base, notes=notes, claude=claude, snap=str(tmp_path / "snap.git"))


async def run(env, s, **kw):
    from gardener import worker as gw
    kw.setdefault("bulk", True)
    wfs = [ImportWorkflow, ReorgPlanWorkflow, ApplyBatchesWorkflow]
    async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=wfs, activities=[*gw.READ, *ia.ACTIVITIES_READ]), \
            Worker(env.client, task_queue=LLM_QUEUE, activities=[*gw.LLM, *ia.ACTIVITIES_LLM]), \
            Worker(env.client, task_queue=WRITE_QUEUE, activities=gw.WRITE):
        handle = await env.client.start_workflow(ImportWorkflow.run, ImportInput(s.base, "fake", **kw), id="import-test", task_queue=SLOW_QUEUE)
        result = await handle.result()
        if result:                                   # let the started `links` job finish while the workers are still up
            try:
                await env.client.get_workflow_handle(f"import-test-links-{handle.result_run_id}").result()
            except RPCError:                         # not started
                pass
        return result, handle


def events(s):
    store = DecisionStore(s.base.state_path)
    try:
        return [text for _, text in store.events(0)]
    finally:
        store.close()


async def test_a_meeting_is_filed_tagged_made_inert_and_recorded_once(setup):
    s = setup
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, handle = await run(env, s)
        assert [p.status for p in made] == ["applied"]
        path = s.vault / made[0].target
        assert path.parent == s.vault / "Projects" and path.name.startswith("2026-12-04 Planning 1 2 (")
        text = path.read_text()
        assert "source: fake-meetings" in text and "- planning" in text and "made-up" not in text
        for live in ("![[", "<script", "```", "[[Secret"):
            assert live not in text
        assert "`https://evil.example/p`" in text
        assert not list((s.home / "imports").iterdir())                     # no staged meeting text left behind
        assert events(s) == []                                              # the follow-on jobs ran without failing
        history = (await handle.fetch_history()).to_json()
        assert SECRET not in history

        again, _ = await run(env, s)                                        # already imported
        assert again == []
        path.unlink()                                                       # deleted by hand: it stays deleted
        assert (await run(env, s))[0] == []


async def test_undo_removes_the_note_and_it_does_not_come_back(setup):
    s = setup
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, s)
        sha = next(b[0] for b in batches(s.snap) if "import-test" in b[2])
        undo(str(s.vault), s.snap, sha, apply=True, state_path=s.base.state_path)
        assert not (s.vault / made[0].target).exists()
        assert (await run(env, s))[0] == []


@pytest.mark.parametrize("answer", [
    {"folder": "Nowhere", "tags": [], "confidence": 1.0},          # never a folder that was not offered
    {"folder": "../outside", "tags": [], "confidence": 1.0},       # never outside the vault
    {"folder": "Projects", "tags": [], "confidence": 0.2},         # not sure enough
])
async def test_a_choice_that_is_not_safe_goes_to_meetings(setup, answer):
    setup.claude.answer = answer
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert made[0].target.startswith("Meetings/") and made[0].status == "applied"


async def test_with_writing_off_nothing_is_fetched_or_sent_to_claude(setup):
    setup.base.git_dir = ""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        assert (await run(env, setup))[0] == []
    assert setup.claude.prompts == [] and not (setup.home / "imports").exists()


async def test_one_unreadable_meeting_does_not_stop_the_others(setup):
    setup.notes.append(note(2))
    setup.notes[0].fields = {"meeting_id": object()}      # staging it fails: it cannot be serialized
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert [p.payload["source_id"] for p in made] == ["m2"]
    assert "1 item(s) from fake could not be read" in events(setup)[0]


async def test_an_unreadable_filing_answer_still_imports_the_meeting(setup):
    setup.claude.answer = {"nonsense": True}
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert made[0].status == "applied" and made[0].target.startswith("Meetings/")


def test_a_very_long_title_still_makes_a_legal_file_name():
    assert len(importing.file_name(note(title="会議" * 200)).encode()) <= 255


@pytest.mark.parametrize("had_baseline", [True, False])
async def test_after_a_bulk_import_propagate_sees_no_old_news(setup, had_baseline):
    s = setup
    store = ChangeStore(s.base.state_path)
    if had_baseline:
        detect_changes(scan_vault(str(s.vault), [".git"]), store)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        await run(env, s)
    assert detect_changes(scan_vault(str(s.vault), [".git"]), store) == []      # neither the meeting nor the older notes
    store.close()


async def test_a_claude_error_part_way_is_retried_without_losing_meetings(setup):
    setup.notes.append(note(2))
    good, calls = setup.claude.messages.create, []

    def flaky(**kw):
        calls.append(1)
        if len(calls) == 2:
            raise ConnectionError("529 overloaded")
        return good(**kw)

    setup.claude.messages.create = flaky
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert [p.status for p in made] == ["applied", "applied"]


@pytest.mark.parametrize("config,rules", [({"import_folder": "../out"}, ""),
                                          ({}, "## Never move\n- Meetings\n")])
async def test_an_unusable_meetings_folder_stops_before_anything_is_read_or_sent(setup, config, rules):
    f = setup.home / "config.json"
    f.write_text(json.dumps({**json.loads(f.read_text()), **config}))
    (setup.vault / "Folder Rules.md").write_text(rules)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        with pytest.raises(WorkflowFailureError):
            await run(env, setup)
    assert setup.claude.prompts == [] and "import folder" in events(setup)[0]


async def test_a_paused_job_is_not_run_by_an_import(setup, monkeypatch):
    async def paused(client, job):
        return job in ("tags", "links")

    monkeypatch.setattr(ia, "_paused", paused)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        _, handle = await run(env, setup)
        history = (await handle.fetch_history()).to_json()
    assert "import-test-frontmatter" in history and "import-test-tags" not in history and "import-test-links" not in history


async def test_a_conflict_copy_stops_the_import(setup, monkeypatch):
    setup.notes.extend(note(i) for i in range(2, 23))                      # two batches of 20
    seen: list = []
    monkeypatch.setattr(activities, "find_conflicts", lambda vault: seen.append(1) or (["x (conflict).md"] if len(seen) > 1 else []))
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert len(made) <= 20 and len(setup.claude.prompts) == 20 and "applying stopped" in " ".join(events(setup))


async def test_a_meeting_that_is_not_final_holds_the_watermark_back(setup):
    setup.notes.append(note(2, title="LIVE call", date="2026-01-02T09:00:00Z"))
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert [p.payload["source_id"] for p in made] == ["m1"]
    assert ia.since_for(setup.base.state_path, "fake", "") <= "2026-01-01"


def test_bracket_runs_cannot_leave_a_link_behind():
    text = importing.render(note(summary="[[[Secret]] ![[[[Other]]", title="[[[[x"), "fake", [])
    assert "[[" not in text


def test_an_evening_meeting_is_dated_the_day_it_happened_here(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        late = note(date="2026-12-05T01:30:00Z")
        assert importing.file_name(late).startswith("2026-12-04 ")
        assert "date: 2026-12-04\n" in importing.render(late, "fake", [])
    finally:
        monkeypatch.undo()
        time.tzset()


def test_release_lets_an_undone_meeting_be_imported_again(tmp_path):
    store = DecisionStore(tmp_path / "state.db")
    store.record_import("fake", "m1", "Meetings/a.md")
    store.record_import("fake", "m2", "Meetings/b.md")
    assert store.release("create:fake:m1") == 1
    assert store.imported("fake") == {"m2"}
    store.close()


@pytest.mark.parametrize("conf,word", [({}, ""), ({"automation": "off"}, "automation"), ({"actions": ["add_tag"]}, "create_note")])
def test_the_command_says_why_config_stops_imports(tmp_path, conf, word):
    (tmp_path / "config.json").write_text(json.dumps(conf))
    why = import_cli.blocked(str(tmp_path))
    assert word in why and bool(why) == bool(word)


def test_dollar_amounts_do_not_become_formulas_but_code_is_left_alone():
    assert importing.no_math("from $5 to $10, see `a$b` and \\$2") == "from \\$5 to \\$10, see `a$b` and \\$2"


async def test_with_claude_off_a_meeting_is_imported_and_claude_is_not_asked(setup):
    (setup.home / "config.json").write_text(json.dumps({"plugins": ["fake"], "claude": False, "sync_check": False}))
    async with await WorkflowEnvironment.start_time_skipping() as env:
        made, _ = await run(env, setup)
    assert made[0].status == "applied" and made[0].target.startswith("Meetings/")
    assert setup.claude.prompts == []
