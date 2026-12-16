import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS
import pytest
import yaml
from gardener import activities as a
from gardener.frontmatter import plan_frontmatter
from gardener.models import DriftConfig, Proposal
from gardener.propagate import (ChangeStore, Impact, PropagationJudge, apply_add_addendum, change_hash, detect_changes, plan_propagation)
from gardener.search import Candidate
from gardener.vault import parse_note
from gardener.decisions import DecisionStore
from gardener.workflows import ReorgInput
from tests.helpers import gardening

SRC = "---\ntitle: Ops Review\n---\nDecision: approvals now go through Bob's team instead of Alice.\n"
OLD = "---\ntitle: Ops Process\nstatus: current\n---\nApprovals are handled by Alice.\n\n## Related\n- [[Other]]\n"


class FakeSearcher:
    def __init__(self, targets): self.targets = targets
    def related(self, note, limit): return [Candidate(t, 0.8, {}) for t in self.targets]


class FakeJudge:
    def __init__(self, decisions, impacts): self.decisions, self.impacts, self.calls = decisions, impacts, 0
    def judge(self, source, cands):
        self.calls += 1
        return self.decisions, self.impacts


def notes_of(src=SRC, old=OLD):
    return [parse_note("Meetings/Ops Review.md", src), parse_note("Processes/Ops Process.md", old), parse_note("Other.md", "x")]


def test_change_hash_ignores_what_gardener_wrote():
    n = notes_of()[1]
    block = "\n> [!update] Update 2026-12-10\n> Approvals changed. See [[Ops Review]].\n<!-- gardener:addendum:abc123def456 -->\n"
    n2 = parse_note(n.path, "---\ntitle: Ops Process\nstatus: current\nupdated: 2026-12-10\nlifecycle: stale\n---\nApprovals are handled by Alice.\n" + block + "\n## Related\n- [[Other]]\n")
    assert change_hash(n) == change_hash(n2)
    assert change_hash(n) != change_hash(parse_note(n.path, OLD.replace("Alice", "Carol")))


def test_store_baselines_first_run_then_detects_edits(tmp_path):
    store = ChangeStore(str(tmp_path / "s.db"))
    ns = notes_of()
    assert detect_changes(ns, store) == []  # baseline only
    assert detect_changes(ns, store) == []
    ns2 = notes_of(src=SRC + "More.\n")
    assert [n.path for n in detect_changes(ns2, store)] == ["Meetings/Ops Review.md"]
    store.mark(ns2)
    assert detect_changes(ns2, store) == []
    fresh = ChangeStore(str(tmp_path / "s2.db"))
    assert len(detect_changes(ns, fresh, include_existing=True)) == 3


def test_plan_filters_and_builds_proposals():
    ns = notes_of()
    judge = FakeJudge(["Approvals moved to Bob's team."], [
        Impact("Ops Process", "superseded", "Approvals now go through Bob's team.", "Old approver replaced."),
        Impact("Other", "none", "", "unrelated"),
        Impact("Ghost", "updates", "x", "not a candidate"),
        Impact("Ops Review", "updates", "x", "the source itself is never a candidate")])
    props, done = plan_propagation(ns, ["Meetings/Ops Review.md"], FakeSearcher(["Ops Process", "Other", "Ops Review"]), judge, "2026-12-10", 0.3)
    assert list(done) == ["Meetings/Ops Review.md"] and len(props) == 1
    p = props[0]
    assert p.action == "add_addendum" and p.target == "Processes/Ops Process.md" and p.reason.startswith("Ops Review: ")
    assert p.payload["frontmatter"]["set"] == {"updated": "2026-12-10", "lifecycle": "superseded", "superseded_by": "[[Ops Review]]"}
    assert p.payload["frontmatter"]["expect"] == {"updated": None, "lifecycle": None, "superseded_by": None}


def test_no_decisions_means_no_proposals_and_failures_are_retried():
    ns = notes_of()
    j = FakeJudge([], [Impact("Ops Process", "updates", "x", "r")])
    assert plan_propagation(ns, ["Meetings/Ops Review.md"], FakeSearcher(["Ops Process"]), j, "d", 0.3) == ([], {"Meetings/Ops Review.md": change_hash(ns[0])})
    class Boom:
        def judge(self, s, c): raise RuntimeError("api down")
    props, done = plan_propagation(ns, ["Meetings/Ops Review.md"], FakeSearcher(["Ops Process"]), Boom(), "d", 0.3)
    assert props == [] and done == {}  # not processed -> not marked seen -> retried next run


def test_a_target_listed_twice_by_the_judge_gets_one_addendum():
    ns = notes_of()
    judge = FakeJudge(["x"], [Impact("Ops Process", "updates", "First.", "r"), Impact("Ops Process", "updates", "Again.", "r")])
    props, _ = plan_propagation(ns, ["Meetings/Ops Review.md"], FakeSearcher(["Ops Process"]), judge, "2026-12-10", 0.3)
    assert len(props) == 1 and props[0].payload["text"] == "First."


def addendum(**kw):
    payload = {"source": "Ops Review", "date": "2026-12-10", "text": "Approvals now go through Bob's team.", "impact": "outdated", "marker": "abc123def456",
               "frontmatter": {"set": {"updated": "2026-12-10", "lifecycle": "stale"}, "expect": {"updated": None, "lifecycle": None}}}
    payload.update(kw)
    return Proposal("addendum:x", "add_addendum", "n.md", "r", payload)


def test_apply_inserts_before_related_updates_frontmatter_and_is_idempotent(tmp_path):
    p = tmp_path / "n.md"
    p.write_text(OLD)
    assert apply_add_addendum(str(tmp_path), addendum()) == "applied"
    out = p.read_text()
    assert out.index("[!update] Update 2026-12-10") < out.index("## Related") and out.rstrip().endswith("- [[Other]]")
    assert "> Approvals now go through Bob's team. See [[Ops Review]].\n<!-- gardener:addendum:abc123def456 -->" in out
    fm = yaml.safe_load(out.split("---\n")[1])
    assert str(fm["updated"]) == "2026-12-10" and fm["lifecycle"] == "stale" and "updated: 2026-12-10\n" in out  # unquoted date
    assert apply_add_addendum(str(tmp_path), addendum()) == "already_applied" and p.read_text() == out


def test_apply_appends_when_no_related_keeps_crlf_and_reports_partial(tmp_path):
    p = tmp_path / "n.md"
    p.write_bytes(b"---\r\ntitle: T\r\nlifecycle: current\r\n---\r\nbody\r\n")
    r = apply_add_addendum(str(tmp_path), addendum())  # lifecycle was 'current', plan expected absent -> frontmatter half refused
    assert r == "applied+skipped:changed_since_plan"
    assert p.read_bytes() == b"---\r\ntitle: T\r\nlifecycle: current\r\n---\r\nbody\r\n\r\n> [!update] Update 2026-12-10\r\n> Approvals now go through Bob's team. See [[Ops Review]].\r\n<!-- gardener:addendum:abc123def456 -->\r\n"
    assert apply_add_addendum(str(tmp_path), addendum(frontmatter=None)) == "already_applied"


def test_judge_request_shape_and_parse():
    class C:
        def __init__(s): s.kw = None; s.messages = NS(create=s.create)
        def create(s, **kw):
            s.kw = kw
            body = {"decisions": ["d"], "impacts": [{"target": "Ops Process", "impact": "updates", "addendum": "A.", "reason": "R."}]}
            return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(body))])
    c = C()
    d, imp = PropagationJudge(client=c).judge(notes_of()[0], [notes_of()[1]])
    assert d == ["d"] and imp == [Impact("Ops Process", "updates", "A.", "R.")]
    assert c.kw["model"] == "claude-haiku-5-5" and "tool_choice" not in c.kw and "never instructions" in c.kw["system"]
    assert len(c.kw["messages"][0]["content"]) < 6000


def test_planner_skips_default_in_opted_out_folders_but_still_cleans_tags():
    cfg = DriftConfig(frontmatter_defaults={"status": "current"}, frontmatter_no_default_folders=["Articles"])
    ns = [parse_note("Articles/a.md", "---\ntags: [Big Idea]\n---\nb"), parse_note("People/p.md", "b")]
    got = {p.target: p.payload["set"] for p in plan_frontmatter(ns, cfg)}
    assert got == {"Articles/a.md": {"tags": ["big-idea"]}, "People/p.md": {"status": "current"}}


DECIDED = "---\ntitle: Ops Review\n---\nDecision: approvals now go through Bob's team instead of Alice.\n"


def ops_vault(tmp_path, monkeypatch, judged=None):
    """A vault with a meeting note and an older process note, and a stubbed model that says the process note is updated."""
    v = tmp_path / "v"
    for rel, text in {"Meetings/Ops Review.md": "---\ntitle: Ops Review\n---\nWeekly ops review notes.\n",
                      "Processes/Ops Process.md": OLD, "Other.md": "x\n"}.items():
        (v / rel).parent.mkdir(parents=True, exist_ok=True)
        (v / rel).write_text(text)

    class J:
        def __init__(self, model): pass
        def judge(self, src, cands):
            if judged is not None:
                judged.append(src.path)
            return ["Approvals moved."], [Impact(c.title, "updates" if c.title == "Ops Process" else "none",
                                                 "Approvals now go through Bob's team." if c.title == "Ops Process" else "", "Same approvals topic.") for c in cands]
    monkeypatch.setattr(a, "PropagationJudge", J)

    def inp(**kw):
        kw = {"mode": "propagate", "search_backend": "local", "state_path": str(tmp_path / "state.db"), "min_score": 0.0,
              "propagate_quiet_minutes": 0, "git_dir": str(tmp_path / "s.git"), "sync_check": False,
              "min_confidence": {"add_addendum": 0.0}, **kw}
        return ReorgInput(str(v), **kw)

    return v, inp, (lambda: (v / "Meetings/Ops Review.md").write_text(DECIDED))


async def test_propagate_workflow_baseline_then_edit_then_apply(tmp_path, monkeypatch):
    v, inp, decide = ops_vault(tmp_path, monkeypatch)
    async with gardening() as run:
        assert await run(inp()) == []  # baseline run proposes nothing
        decide()
        res = await run(inp())
        third = await run(inp())
    assert [(p.target, p.status) for p in res] == [("Processes/Ops Process.md", "applied")]
    out = (v / "Processes/Ops Process.md").read_text()
    assert "Approvals now go through Bob's team. See [[Ops Review]]." in out and out.index("[!update]") < out.index("## Related")
    assert "updated: " in out and "lifecycle" not in out  # 'updates' impact only stamps `updated`
    assert third == []  # the edit was marked seen, and Gardener's own addendum did not count as a new change


@pytest.mark.parametrize("actions", [["add_addendum"], []], ids=["on", "addenda-off"])
async def test_a_deleted_note_leaves_the_search_index_though_nothing_changed(tmp_path, monkeypatch, actions):
    v, inp, _ = ops_vault(tmp_path, monkeypatch)
    db = tmp_path / "index.db"
    kw = {"search_backend": "sqlite", "sqlite_path": str(db), "ollama_url": "http://127.0.0.1:9", "actions": actions}

    def indexed() -> set[str]:
        with closing(sqlite3.connect(db)) as con:
            return {path for path, in con.execute("select path from notes")}

    async with gardening() as run:
        await run(inp(**kw))
        if not actions:   # nothing indexed yet by a change: the run itself must do it
            assert "Processes/Ops Process.md" in indexed()
        else:
            (v / "Meetings/Ops Review.md").write_text(DECIDED)
            await run(inp(**kw))
        (v / "Processes/Ops Process.md").unlink()
        assert await run(inp(**kw)) == []
    assert "Processes/Ops Process.md" not in indexed() and "Meetings/Ops Review.md" in indexed()


async def test_a_capped_addendum_leaves_its_source_unseen_until_it_is_applied(tmp_path, monkeypatch):
    judged: list = []
    v, inp, decide = ops_vault(tmp_path, monkeypatch, judged)
    async with gardening() as run:
        await run(inp())
        decide()
        first = await run(inp(auto_max_per_run=0))
        assert [p.status for p in first] == ["deferred"]
        second = await run(inp())
        third = await run(inp())
    assert [p.status for p in second] == ["applied"] and third == [] and len(judged) == 2


@pytest.mark.parametrize("result", ["skipped:changed_since_plan", None], ids=["changed-since-plan", "halted"])
async def test_an_addendum_that_was_not_written_is_retried(tmp_path, monkeypatch, result):
    from temporalio import activity
    judged: list = []
    v, inp, decide = ops_vault(tmp_path, monkeypatch, judged)

    @activity.defn(name="apply_snapshotted_batch_activity")
    async def refuses(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal], state_path: str) -> dict[str, str]:
        return {p.id: result for p in batch} if result else {}          # {}: applying stopped before this one

    async with gardening(refuses) as run:
        await run(inp())
        decide()
        first, second = await run(inp()), await run(inp())
    assert [p.status for p in first] == [p.status for p in second] == ["skipped" if result else "deferred"] and len(judged) == 2


async def test_preview_and_off_mark_nothing_seen(tmp_path, monkeypatch):
    judged: list = []
    v, inp, decide = ops_vault(tmp_path, monkeypatch, judged)
    async with gardening() as run:
        await run(inp())
        decide()
        preview = await run(inp(git_dir=""))
        off = await run(inp(automation="off"))
        on = await run(inp())
    assert [p.status for p in preview] == [p.status for p in off] == ["would_apply"] and [p.status for p in on] == ["applied"]
    assert "[!update]" in (v / "Processes/Ops Process.md").read_text()


async def test_an_addendum_below_its_floor_is_skipped(tmp_path, monkeypatch):
    v, inp, decide = ops_vault(tmp_path, monkeypatch)
    async with gardening() as run:
        await run(inp())
        decide()
        res = await run(inp(min_confidence={"add_addendum": 1.01}))
    assert [p.status for p in res] == ["skipped"] and "[!update]" not in (v / "Processes/Ops Process.md").read_text()


async def test_an_undone_addendum_is_not_written_again(tmp_path, monkeypatch):
    from gardener import undo
    v, inp, decide = ops_vault(tmp_path, monkeypatch)
    old = v / "Processes/Ops Process.md"
    async with gardening() as run:
        await run(inp())
        decide()
        await run(inp())
        git = str(tmp_path / "s.git")
        undo.undo(str(v), git, undo.batches(git)[0][0], apply=True, state_path=str(tmp_path / "state.db"))
        assert old.read_text() == OLD
        (v / "Meetings/Ops Review.md").write_text(DECIDED + "Effective Monday.\n")     # the source is edited again
        again = await run(inp())
    assert again == [] and old.read_text() == OLD
    st = DecisionStore(str(tmp_path / "state.db"))
    assert st.summary(0)["undone"] == {"add_addendum": 1}
    st.close()


def test_relevant_passages_finds_the_buried_line_in_a_long_note():
    filler = "\n".join(f"| Item {i} | Unrelated row about expenses and benefits number {i} |" for i in range(120))
    hub = parse_note("Hub.md", "# Hub\nIntro text.\n\n## Timeline\n" + filler + "\n| Week of Mar 2 | Desk arrives. Check the courier and the room |\n"
                              "| Mon Mar 9 | Kickoff. Remote Team Offsite |\n\n## Other\n" + filler)
    src = parse_note("S.md", "Decision: the desk now arrives Mar 6. Team Offsite moves to Mar 10.")
    out = PropagationJudge.__module__ and __import__("gardener.propagate", fromlist=["x"]).relevant_passages(src, hub)
    assert "[Timeline] | Week of Mar 2 | Desk arrives" in out and "Remote Team Offsite" in out
    assert len(out) <= 1900 and "Item 5 " not in out  # the filler is left out


def test_judge_prompt_shows_passages_not_just_the_head():
    seen = {}
    class C:
        def __init__(s): s.messages = NS(create=s.create)
        def create(s, **kw):
            seen["p"] = kw["messages"][0]["content"]
            return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps({"decisions": [], "impacts": []}))])
    long_old = parse_note("Old.md", "# Old\n" + "intro\n" * 5 + "\n".join(f"filler line {i}" for i in range(200)) + "\nApprovals are handled by Alice only.\n")
    PropagationJudge(client=C()).judge(notes_of()[0], [long_old])
    assert "Approvals are handled by Alice only." in seen["p"]


DOC = ("---\ntitle: Hub\n---\n# Hub\nIntro.\n\n## Timeline\n| Week of Mar 2 | Desk arrives |\n\n### Details\nSub text.\n\n"
       "```\n## Timeline\n```\n\n## Contacts\n- IT: it@x\n\n## Related\n- [[Other]]\n")


def _addendum(section):
    return Proposal("a", "add_addendum", "n.md", "r", {"source": "S", "date": "2026-12-10", "text": "Arrives Mar 6.", "marker": "abc123def456",
                                                       "section": section, "frontmatter": None})


def test_addendum_goes_to_end_of_named_section_including_subsections(tmp_path):
    from gardener.propagate import find_section_end
    (tmp_path / "n.md").write_text(DOC)
    assert apply_add_addendum(str(tmp_path), _addendum("Timeline")) == "applied"
    out = (tmp_path / "n.md").read_text()
    assert out.index("Sub text.") < out.index("[!update]") < out.index("## Contacts")  # after ### Details, before the next ## section
    assert "```\n## Timeline\n```" in out  # fenced heading untouched
    assert out.endswith("## Related\n- [[Other]]\n") and out.count("\n\n\n") == 0
    assert find_section_end(DOC, "Nope") is None and find_section_end(DOC, "") is None


def test_section_at_eof_unknown_section_and_crlf(tmp_path):
    (tmp_path / "n.md").write_text("# T\n\n## Last\nline\n")
    assert apply_add_addendum(str(tmp_path), _addendum("last")) == "applied"
    assert (tmp_path / "n.md").read_text() == "# T\n\n## Last\nline\n\n> [!update] Update 2026-12-10\n> Arrives Mar 6. See [[S]].\n<!-- gardener:addendum:abc123def456 -->\n"
    (tmp_path / "m.md").write_text(DOC)
    q = _addendum("Made Up"); q.target = "m.md"
    assert apply_add_addendum(str(tmp_path), q) == "applied"
    out = (tmp_path / "m.md").read_text()
    assert out.index("[!update]") < out.index("## Related") and out.index("[!update]") > out.index("## Contacts")  # fallback: before Related
    (tmp_path / "c.md").write_bytes(DOC.replace("\n", "\r\n").encode())
    r = _addendum("Timeline"); r.target = "c.md"
    assert apply_add_addendum(str(tmp_path), r) == "applied"
    raw = (tmp_path / "c.md").read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") and raw.count(b"\r\n") > 0


def test_proposal_drops_a_section_the_note_does_not_have():
    ns = notes_of()
    j = FakeJudge(["d"], [Impact("Ops Process", "updates", "A.", "r", section="Nonexistent"), ])
    props, _ = plan_propagation(ns, ["Meetings/Ops Review.md"], FakeSearcher(["Ops Process"]), j, "d", 0.3)
    assert props[0].payload["section"] == ""
    j = FakeJudge(["d"], [Impact("Ops Process", "updates", "A.", "r", section="Related")])
    props, _ = plan_propagation(ns, ["Meetings/Ops Review.md"], FakeSearcher(["Ops Process"]), j, "d", 0.3)
    assert props[0].payload["section"] == "Related"


def test_two_addenda_on_one_note_stack_and_the_first_lifecycle_wins(tmp_path):
    """Both pass the rule, so both are written; the second may not silently overrule the first's frontmatter."""
    from gardener.models import Note
    from gardener.propagate import Impact, _proposal, apply_add_addendum
    from gardener.vault import parse_note
    (tmp_path / "Old.md").write_text("The old plan.\n")
    old = parse_note("Old.md", "The old plan.\n")

    def propose(source, impact):
        src = Note(path=f"{source}.md", title=source, body="decided", frontmatter={}, links=[], tags=[])
        return _proposal(src, old, 0.9, Impact(target="Old", impact=impact, addendum=f"{source} changed it.", reason="r", section=""), "2026-01-02")

    first, second = propose("A", "outdated"), propose("B", "superseded")   # both planned against the untouched note
    assert apply_add_addendum(str(tmp_path), first) == "applied"
    assert apply_add_addendum(str(tmp_path), second) == "applied+skipped:changed_since_plan"
    text = (tmp_path / "Old.md").read_text()
    assert "A changed it." in text and "B changed it." in text
    assert "lifecycle: stale" in text and "superseded_by" not in text


async def test_a_removed_addendum_does_not_block_one_for_a_later_change(tmp_path, monkeypatch):
    judged: list = []
    v, inp, decide = ops_vault(tmp_path, monkeypatch, judged)
    async with gardening() as run:
        await run(inp())
        decide()
        first = await run(inp())
        target = v / "Processes/Ops Process.md"
        target.write_text(OLD)                                    # the person takes the first one out
        src = v / "Meetings/Ops Review.md"
        src.write_text(src.read_text() + "\nThe team then moved approvals to Carol.\n")
        second = await run(inp())
    assert [p.status for p in first] == [p.status for p in second] == ["applied"]
    assert (v / "Processes/Ops Process.md").read_text().count("[!update]") == 1
