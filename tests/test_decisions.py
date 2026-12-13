"""The rule that decides every proposal (decisions.skip_reason) and the memory of what was decided."""
import sqlite3, time

import pytest

from gardener import history
from gardener.decisions import (ACTIONS, FLOORS, JUDGE_MEMORY_DAYS, JUDGED_OUT, DecisionStore, drop_rejected, reject_key, scopes,
                                skip_reason)
from gardener.llm import Verdict, apply_verdicts
from gardener.models import DriftConfig, Note, Proposal, ReorgInput
from gardener.privacy import is_hidden
from tests.helpers import gardening

EVIDENCE = {"links": 2, "tags": 1, "similar": 0}


def fm(path, **setv): return Proposal(f"fm:{path}", "set_frontmatter", path, "r", {"set": setv or {"status": "current"}, "expect": {}})
def addendum(target, src, marker): return Proposal(f"addendum:{target}<-{src}:{marker}", "add_addendum", target, "r", {"source": src, "text": "t", "impact": "updates", "section": ""})
def _p(action, conf, **payload): return Proposal(f"{action}:x", action, "a.md", "r", payload, conf)
def _prop(action, target, conf=0.9, **payload): return Proposal(f"{action}:{target}", action, target, "r", payload, conf)


# ---------------------------------------------------------------- the rule

def test_the_actions_and_floors_are_the_documented_ones():
    assert set(ACTIONS) == {"set_frontmatter", "rename_tag", "add_tag", "add_link", "move", "add_addendum", "create_note"}   # create_note has a safety condition, not a floor
    assert FLOORS == {"rename_tag": 0.9, "add_tag": 0.85, "add_link": 0.55, "move": 0.9, "add_addendum": 0.5}
    assert ReorgInput("/v").actions == list(ACTIONS) and ReorgInput("/v").automation == "on"       # a new install changes notes


@pytest.mark.parametrize("action,floor,payload", [
    ("rename_tag", 0.9, {"old": "a", "new": "b"}), ("add_tag", 0.85, {"tag": "x"}), ("add_link", 0.55, {"link": "b", "judged": True}),
    ("move", 0.9, {"to": "X/a.md", "evidence": EVIDENCE}), ("add_addendum", 0.5, {"text": "t"})])
def test_each_floor_applies_at_it_and_skips_below_it(action, floor, payload):
    assert skip_reason(_p(action, floor, **payload), ACTIONS) == ""
    assert skip_reason(_p(action, floor - 0.01, **payload), ACTIONS) == f"confidence {floor - 0.01:g} below {floor:g}"


def test_frontmatter_has_no_floor_and_config_can_raise_or_lower_one():
    assert skip_reason(_p("set_frontmatter", 0.1, set={}), ACTIONS) == ""
    assert skip_reason(_p("add_tag", 0.7, tag="x"), ACTIONS, {"add_tag": 0.6}) == ""
    assert skip_reason(_p("set_frontmatter", 0.8, set={}), ACTIONS, {"set_frontmatter": 0.9}).startswith("confidence")


def test_only_enabled_and_known_actions_are_applied():
    assert skip_reason(_p("set_frontmatter", 1.0, set={}), []) == "action not enabled"
    assert skip_reason(_p("add_tag", 1.0, tag="x"), ["rename_tag"]) == "action not enabled"
    assert skip_reason(_p("write_taxonomy", 1.0, text="t"), ["write_taxonomy"]) == "action not enabled"   # no longer a thing Gardener does


def test_a_link_needs_the_judge():
    assert skip_reason(_p("add_link", 1.0, link="b"), ACTIONS) == "not judged by Claude"
    unjudged = _p("add_link", 1.0, link="b", judged=True); unjudged.reason = "B looks related (semantic 0.8) (unjudged)"
    assert skip_reason(unjudged, ACTIONS) == "not judged by Claude"
    a, b = Note("a.md", "a"), Note("b.md", "b")
    prop = Proposal("link:a.md->b", "add_link", "a.md", "r", {"link": "b"}, 0.95)
    kept = apply_verdicts([a, b], [prop], {"a.md": [Verdict("b", True, "same project", 5)]})
    assert kept[0].payload["judged"] is True and skip_reason(kept[0], ACTIONS) == ""


@pytest.mark.parametrize("evidence", [None, {"links": 1, "tags": 0, "similar": 0}, {"links": 4, "tags": 0, "similar": 0},
                                      {"links": 1, "tags": 1, "similar": 0}, {"links": 3, "tags": 0.5, "similar": 0}],
                         ids=["none", "one-link", "one-kind", "too-few", "second-kind-too-weak"])
def test_a_move_needs_three_units_of_two_kinds(evidence):
    p = _p("move", 1.0, to="X/a.md", **({"evidence": evidence} if evidence else {}))
    assert skip_reason(p, ACTIONS) == "weak evidence for a move"


@pytest.mark.parametrize("p", [
    _prop("set_frontmatter", "Payroll/a.md"), _prop("add_link", "A/x.md", link="W-4", link_path="Payroll/W-4.md"),
    _prop("move", "inbox/x.md", to="Payroll/x.md"), _prop("move", "Payroll/x.md", to="A/x.md"),
    addendum("A/t.md", "Payroll/s.md", "m"), addendum("Payroll/t.md", "A/s.md", "m")],
    ids=["target", "link-target", "move-into", "move-out", "addendum-source", "addendum-target"])
def test_anything_touching_a_private_folder_is_hidden(p):
    assert is_hidden(p, DriftConfig(no_llm_folders=["Payroll"])) and not is_hidden(p, DriftConfig())


async def test_a_run_never_applies_a_private_proposal_even_if_a_planner_made_one(tmp_path):
    """The planners already leave private notes alone; the workflow checks again before writing."""
    from temporalio import activity
    v = tmp_path / "v"; (v / "Payroll").mkdir(parents=True)
    (v / "Payroll/a.md").write_text("secret\n"); (v / "b.md").write_text("body\n")

    @activity.defn(name="plan_frontmatter_activity")
    async def leaky(vault_path: str, cfg: DriftConfig) -> list[Proposal]:
        return [fm("Payroll/a.md"), fm("b.md")]

    state = str(tmp_path / "state.db")
    async with gardening(leaky) as run:
        props = await run(ReorgInput(str(v), mode="frontmatter", state_path=state, git_dir=str(tmp_path / "s.git"), sync_check=False,
                                     config=DriftConfig(no_llm_folders=["Payroll"])))
    assert {p.target: p.status for p in props} == {"Payroll/a.md": "skipped", "b.md": "applied"}
    assert (v / "Payroll/a.md").read_text() == "secret\n" and "status: current" in (v / "b.md").read_text()
    st = DecisionStore(state)
    assert [r[2] for r in st.suppressed()] == ["private folder"] and st.rejected() == {"fm:b.md#status"}
    st.close()      # the private one is only skipped; what was applied is settled


# ---------------------------------------------------------------- memory

def test_an_undone_addendum_stays_undone_after_the_source_is_edited():
    first, edited = addendum("T.md", "S.md", "aaaaaaaaaaaa"), addendum("T.md", "S.md", "bbbbbbbbbbbb")
    assert reject_key(first) == reject_key(edited) != reject_key(addendum("T.md", "Other.md", "aaaaaaaaaaaa"))
    assert drop_rejected([edited, fm("a.md")], {reject_key(first)}) == [fm("a.md")]


def test_frontmatter_is_remembered_per_change_not_per_note():
    assert reject_key(fm("a.md", status="current")) != reject_key(fm("a.md", tags=["x"]))


def test_scopes_name_the_pattern_of_each_action():
    assert scopes(_prop("add_link", "Articles/Sub/Deep/x.md", link="Bob")) == ["add_link|link:bob"]     # the value, not where the note lives
    assert scopes(_prop("add_tag", "x.md", tag="temporal")) == ["add_tag|tag:temporal"]
    assert scopes(_prop("rename_tag", "A/x.md", old="a", new="b")) == ["rename_tag|a->b"]
    assert scopes(_prop("move", "inbox/x.md", to="Projects/Paid Once/x.md")) == ["move|to:Projects/Paid Once"]
    assert scopes(_prop("set_frontmatter", "A/x.md", set={}))[0] == "set_frontmatter|folder:A"


def test_what_is_undone_is_never_proposed_again_and_only_the_reversed_files_count(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    move = _prop("move", "inbox/x.md", to="P/x.md")
    tag, other = _prop("add_tag", "A/y.md", tag="t"), _prop("add_tag", "A/z.md", tag="t")
    st.record_applying("before batch 1 [w]", [move, tag, other])
    st.record_applying("before batch 1 [w]", [move])                                             # a retried attempt
    assert st.record_undone("before batch 1 [other-run]", ["A/y.md"]) == 0
    assert st.record_undone("before batch 1 [w]", ["P/x.md", "A/y.md"]) == 2                      # a move is found by its new place too
    assert st.rejected() == {reject_key(move), reject_key(tag)}
    assert st.summary(0)["undone"] == {"move": 1, "add_tag": 1}
    st.record_undone("before batch 1 [w]", ["A/y.md"])
    assert st.summary(0)["undone"] == {"move": 1, "add_tag": 1}                                   # not logged twice


def test_a_proposal_that_changed_nothing_is_not_undone_with_its_batch(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    a, b = _prop("add_link", "n.md", link="A"), _prop("add_tag", "n.md", tag="t")
    st.record_applying("b1", [a, b])
    st.forget_applying("b1", [reject_key(a)])
    st.record_undone("b1", ["n.md"])
    assert st.rejected() == {reject_key(b)}


def test_skipped_is_logged_once_and_never_permanent(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    p = _prop("add_link", "A/x.md", 0.4, link="B")
    assert len(st.record_suppressed([(p, "confidence 0.4 below 0.8")])) == 1
    assert st.record_suppressed([(p, "confidence 0.41 below 0.8")]) == []                        # same proposal, same kind: not logged again
    assert len(st.record_suppressed([(p, "not judged by Claude")])) == 1                          # a different kind is
    assert st.rejected() == set() and len(st.suppressed()) == 2


def test_a_judged_out_link_is_passed_over_for_a_while_then_judged_again(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    p = _prop("add_link", "A/x.md", 0.9, link="B")
    st.record_suppressed([(p, JUDGED_OUT)])
    assert st.judged_out() == {reject_key(p)} and st.rejected() == set()
    st.db.execute("update decisions set ts = ?", (time.time() - (JUDGE_MEMORY_DAYS + 1) * 86400,))
    assert st.judged_out() == set()
    st.record_suppressed([(p, JUDGED_OUT)])                                                      # judged out again: the 90 days restart
    assert st.judged_out() == {reject_key(p)}


def test_what_an_earlier_version_rejected_stays_rejected(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    st.db.execute("insert into decisions(key, action, decision, ts) values ('link:a', 'add_link', 'rejected', 1)")
    st.db.execute("insert into decisions(key, action, decision, ts) values ('link:b', 'add_link', 'auto_rejected', 1)")
    assert st.rejected() == {"link:a", "link:b"}


def test_release_matches_exact_scopes_and_keys_not_substrings_and_can_dry_run(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    for name, link in (("a", "ai"), ("b", "airflow"), ("c", "café")):
        p = _prop("add_link", f"A/{name}.md", 0.9, link=link); p.id = f"link:{name}"
        st.record_applying("b1", [p]); st.record_undone("b1", [p.target])
        st.db.execute("update decisions set scopes = ? where key = ?", (f'["add_link|link:{link}"]', p.id))
    for bad in ("add", "add_link", "ai", "  x "):
        with pytest.raises(ValueError):
            st.release(bad)
    assert st.release("add_link|link:ai", dry_run=True) == 1 and len(st.rejected()) == 3      # dry run removes nothing; "airflow" not matched
    assert st.release("add_link|link:ai") == 1 and len(st.rejected()) == 2
    st.db.execute("""update decisions set scopes = '["add_link|link:café"]' where key = 'link:c'""")
    assert st.release("add_link|link:café") == 1                                              # non-ASCII scopes match
    assert st.release("link:b") == 1 and st.rejected() == set()


def test_an_older_state_db_gains_the_new_columns_and_tables(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("create table decisions(key text, action text, decision text, ts real)")
    db.execute("insert into decisions values ('link:a->b', 'add_link', 'approved', 1.0)")
    db.commit(); db.close()
    st = DecisionStore(path)
    p = _prop("add_link", "A/x.md", 0.9, link="B"); p.status = "applied"
    st.record([p])
    assert st.stats() == [("add_link", 2, 0, 0, 0.9)]                                          # the old row has no confidence: ignored
    st.add_event("x")
    assert [t for _, t in st.events(0)] == ["x"]


def test_history_cli_stats_skipped_and_release(tmp_path, capsys):
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    st.record_suppressed([(_prop("add_link", "A/x.md", 0.4, link="B"), "confidence 0.4 below 0.8")])
    ok = _prop("add_link", "A/y.md", 0.8, link="C"); ok.status = "applied"
    st.record([ok]); st.close()
    assert history.main(["stats", "--state", path]) == 0
    out = capsys.readouterr().out
    assert "applied" in out and "min conf" in out and "add_link" in out and "0.80" in out
    history.main(["skipped", "--state", path])
    out = capsys.readouterr().out
    assert "link:A/x.md" in out and "confidence 0.4 below 0.8" in out and "1 skipped" in out
    history.main(["release", "add_link:A/x", "--dry-run", "--state", path])
    assert "would release 1 row(s)" in capsys.readouterr().out
    history.main(["release", "add_link:A/x", "--state", path])
    assert "released 1 row(s)" in capsys.readouterr().out
    assert history.main(["release", "x", "--state", path]) == 2
    assert "at least 3 characters" in capsys.readouterr().out
    history.main(["skipped", "--state", path])
    assert "nothing skipped" in capsys.readouterr().out
    assert history.main([]) == 0 and history.main(["yes"]) == 2


async def test_a_below_floor_proposal_is_logged_once_and_not_remembered(tmp_path):
    v, state = tmp_path / "v", str(tmp_path / "state.db")
    v.mkdir()
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")                              # status default -> set_frontmatter at 0.8
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, git_dir=str(tmp_path / "s.git"), sync_check=False,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}), min_confidence={"set_frontmatter": 0.9})
    async with gardening() as run:
        first, second = await run(inp), await run(inp)
    assert [p.status for p in first + second] == ["skipped", "skipped"] and "status" not in (v / "a.md").read_text()
    st = DecisionStore(state)
    rows = st.suppressed()
    assert len(rows) == 1 and rows[0][1] == "set_frontmatter" and rows[0][2] == "confidence 0.8 below 0.9"   # logged once, not twice
    assert st.rejected() == set()
    st.close()
