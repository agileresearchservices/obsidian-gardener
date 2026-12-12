import time
import asyncio, uuid
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener.approve import pick_ids, render_groups
from gardener.decisions import AUTO_SAFE, DecisionStore, drop_rejected, reject_key
from gardener.models import DriftConfig, Proposal
from gardener.workflows import (SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, Decision, ReorgInput, ReorgPlanWorkflow)
from gardener.workflows import ApprovalWorkflow
from tests.helpers import start_plan


def fm(path, **setv): return Proposal(f"fm:{path}", "set_frontmatter", path, "r", {"set": setv or {"status": "current"}, "expect": {}})
def addendum(target, src, marker): return Proposal(f"addendum:{target}<-{src}:{marker}", "add_addendum", target, "r", {"source": src, "text": "t", "impact": "updates", "section": ""})


def test_rejected_addendum_stays_rejected_after_the_source_is_edited():
    first, edited = addendum("T.md", "S.md", "aaaaaaaaaaaa"), addendum("T.md", "S.md", "bbbbbbbbbbbb")
    assert reject_key(first) == reject_key(edited) != reject_key(addendum("T.md", "Other.md", "aaaaaaaaaaaa"))
    assert drop_rejected([edited, fm("a.md")], {reject_key(first)}) == [fm("a.md")]


def test_rejected_frontmatter_is_per_change_not_per_note():
    assert reject_key(fm("a.md", status="current")) != reject_key(fm("a.md", tags=["x"]))


def test_store_remembers_and_counts(tmp_path):
    s = DecisionStore(str(tmp_path / "st.db"))
    a1, a2, f1, f2 = addendum("T.md", "S.md", "x"), addendum("U.md", "S.md", "y"), fm("a.md"), fm("b.md")
    a1.status, a2.status, f1.status, f2.status = "approved", "rejected", "approved", "pending"
    s.record([a1, a2, f1, f2], auto={f1.id})
    assert s.rejected() == {reject_key(a2)}  # pending proposals are not decisions
    assert s.stats() == [("add_addendum", 1, 1, 0), ("set_frontmatter", 0, 0, 1)]
    s.close()
    assert DecisionStore(str(tmp_path / "st.db")).rejected() == {reject_key(a2)}  # durable


def test_grouped_list_collapses_identical_changes_and_group_approval():
    props = [fm(f"n{i}.md") for i in range(26)] + [addendum("T.md", "IT sync", "m")]
    text = render_groups(props)
    assert "== set status=current  (26 proposals" in text and text.count("fm:n") == 3 and "and 23 more" in text
    assert "== addenda from IT sync  (1 proposal;" in text
    assert render_groups(props, full=True).count("fm:n") == 26
    assert len(pick_ids(props, [], group="status=current")) == 26 and pick_ids(props, ["addendum:*"]) == [props[-1].id]


def test_only_mechanical_actions_can_be_auto_approved():
    assert AUTO_SAFE == {"set_frontmatter", "rename_tag", "add_tag", "add_link", "move"}


def _p(action, conf, **payload):
    return Proposal(f"{action}:x", action, "a.md", "r", payload, conf)


def test_auto_ok_needs_opt_in_a_mechanical_action_the_confidence_floor_and_no_new_tag():
    from gardener.decisions import auto_ok, digest_key
    rn, tag = _p("rename_tag", 0.9, old="a", new="b"), _p("add_tag", 0.9, tag="x", new=False)
    assert not auto_ok(rn, [])                                            # nothing is auto-approved unless opted in
    assert auto_ok(rn, ["rename_tag"]) and not auto_ok(tag, ["rename_tag"])
    assert not auto_ok(_p("rename_tag", 0.89, old="a", new="b"), ["rename_tag"])               # below the 0.9 floor
    assert auto_ok(_p("add_tag", 0.85, tag="x"), ["add_tag"]) and not auto_ok(_p("add_tag", 0.84, tag="x"), ["add_tag"])
    assert not auto_ok(_p("add_tag", 0.99, tag="x", new=True), ["add_tag"])                     # a brand-new tag always needs a human
    assert not auto_ok(_p("add_link", 1.0, link="b"), ["rename_tag"])                              # opt-in is per action
    assert auto_ok(_p("add_link", 0.8, link="b", judged=True), ["add_link"]) and not auto_ok(_p("add_link", 0.79, link="b", judged=True), ["add_link"])
    assert not auto_ok(_p("add_link", 1.0, link="b"), ["add_link"])                              # no judged marker: the LLM judge never kept it
    unjudged = _p("add_link", 1.0, link="b"); unjudged.reason = "B looks related (semantic 0.8) (unjudged)"
    assert not auto_ok(unjudged, ["add_link"])                                                   # the LLM judge never saw it
    ev = {"links": 2, "tags": 1, "similar": 0}
    assert auto_ok(_p("move", 0.9, to="X/a.md", evidence=ev), ["move"]) and not auto_ok(_p("move", 0.89, to="X/a.md", evidence=ev), ["move"])
    assert not auto_ok(_p("move", 1.0, to="X/a.md"), ["move"])                                   # no evidence recorded
    assert not auto_ok(_p("move", 1.0, to="X/a.md", evidence={"links": 1, "tags": 0, "similar": 0}), ["move"])      # one wikilink is not enough
    assert not auto_ok(_p("move", 1.0, to="X/a.md", evidence={"links": 4, "tags": 0, "similar": 0}), ["move"])      # nor is one kind of evidence
    assert not auto_ok(_p("add_addendum", 1.0, text="t"), ["add_addendum"])   # model-written prose always needs a person
    assert not auto_ok(_p("write_taxonomy", 1.0, text="t"), ["write_taxonomy"])                  # creating a note always needs a click
    assert auto_ok(_p("add_tag", 0.7, tag="x"), ["add_tag"], {"add_tag": 0.6})                  # config can lower a floor
    assert auto_ok(_p("set_frontmatter", 0.8, set={}), ["set_frontmatter"])
    assert digest_key(rn) == "renames:high"                                                      # a rename's payload "new" is the new name, not a new tag


def test_digest_keys_group_by_kind_and_tier_not_by_note():
    from gardener.decisions import digest_key, digest_label, key_matches
    l1, l2 = _p("add_link", 0.9, link="b", judged=True), _p("add_link", 0.5, link="c", judged=True)
    l1.target, l2.target = "a.md", "z.md"
    assert digest_key(l1) == digest_key(_p("add_link", 0.95, link="q", judged=True)) == "links:high" and digest_key(l2) == "links:low"
    assert digest_key(_p("add_link", 0.99, link="q")) == "links:low"                              # the judge never kept it: never "high"
    assert digest_key(_p("add_tag", 0.99, tag="x", new=True)) == "newtag:x"                      # a new tag is decided one tag at a time, never bulk-high
    assert digest_label("newtag:x") == "New tag #x"
    assert digest_key(_p("move", 1.0, to="Projects/a.md")) == "moves:high" and digest_key(_p("add_addendum", 0.5, text="t")) == "addenda:low"
    assert digest_key(_p("write_taxonomy", 1.0, text="t")) == "g:create a.md"
    assert key_matches("all:high", l1) and not key_matches("all:high", l2)
    assert not key_matches("all:high", _p("move", 1.0, to="P/a.md")) and not key_matches("all:high", _p("add_addendum", 1.0, text="t"))   # riskier kinds keep their own rows
    assert digest_label("renames:low") == "Tag renames (needs a look)" and digest_label("all:high") == "All high-confidence"


async def test_workflow_auto_approves_frontmatter_only_remembers_rejections_and_logs(tmp_path):
    v, state = tmp_path / "v", str(tmp_path / "state.db")
    v.mkdir()
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
    (v / "b.md").write_text("---\ntitle: B\n---\nbody\n")
    cfg = DriftConfig(frontmatter_defaults={"status": "current"})
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    mk = lambda auto: ReorgInput(str(v), mode="frontmatter", config=cfg, state_path=state, auto_approve=auto, git_dir=str(tmp_path / "s.git"), batch_size=5, approval_timeout_days=1)
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity, a.clear_pending_activity, a.record_decisions_activity]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, a.settle_activity]):
            # run 1: manual; reject a.md, approve b.md
            h = await start_plan(env, mk([]))
            for _ in range(100):
                pend = await h.query(ApprovalWorkflow.pending)
                if pend: break
                await asyncio.sleep(0.1)
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:a.md"], False))
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:b.md"], True))
            await h.result()
            # run 2: a.md was rejected so it is not proposed; ask for auto-approve of frontmatter AND addenda (only the first is honoured)
            res = await env.client.execute_workflow(ReorgPlanWorkflow.run, mk(["set_frontmatter", "add_addendum"]), id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    assert (v / "b.md").read_text().count("status: current") == 1 and "status" not in (v / "a.md").read_text()
    assert res == []  # b.md already done, a.md rejected -> nothing left to propose
    stats = DecisionStore(state).stats()
    assert stats == [("set_frontmatter", 1, 1, 0)]


async def test_workflow_auto_approves_opted_in_renames_but_leaves_other_proposals_waiting(tmp_path):
    v = tmp_path / "v"; (v / "Cust").mkdir(parents=True); (v / "Other").mkdir()
    for i in range(8):
        (v / f"Cust/n{i}.md").write_text("---\ntags: [customer, acme]\n---\ncall\n")
    (v / "Cust/new.md").write_text("Acme renewal. Acme contract.\n")                       # -> add_tag acme (not opted in: waits)
    for i in range(3):
        (v / f"Other/m{i}.md").write_text("---\ntags: [meeting-notes, team]\n---\nx\n")
    (v / "Other/v.md").write_text("---\ntags: [meetingnotes, team]\n---\nx\n")              # -> rename_tag meetingnotes->meeting-notes (hyphen variant: 0.9, opted in)
    (v / "Other/w.md").write_text("---\ntags: [teams, meeting-notes]\n---\nx\n")             # -> teams->team is a plural guess: 0.7, always waits
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="tags", approval_timeout_days=1, search_backend="local", sync_check=False,
                     git_dir=str(tmp_path / "s.git"), auto_approve=["rename_tag"])
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_tags_activity]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, a.settle_activity]):
            h = await start_plan(env, inp)
            pend = await h.query(ApprovalWorkflow.pending)
            assert sorted((p.action, p.payload.get("tag") or p.payload["old"]) for p in pend) == [("add_tag", "acme"), ("rename_tag", "teams")]   # the hyphen rename was approved without asking; the plural guess waits
            await h.signal(ApprovalWorkflow.decide, Decision([p.id for p in pend if p.action == "add_tag"], True))
            approved = await asyncio.wait_for(h.result(), 30)
    assert sorted(p.action for p in approved) == ["add_tag", "rename_tag"]
    assert "tags: [meeting-notes, team]" in (v / "Other/v.md").read_text() and "acme" in (v / "Cust/new.md").read_text()
    assert "tags: [teams, meeting-notes]" in (v / "Other/w.md").read_text()                              # the plural guess was not applied


# ---------------------------------------------------------------- auto-reject

def _prop(action, target, conf=0.9, **payload):
    return Proposal(f"{action}:{target}", action, target, "r", payload, conf)


def test_floor_rejects_strictly_below_and_only_for_listed_actions():
    from gardener.decisions import auto_reject_reason, reason_kind
    link = _prop("add_link", "A/x.md", 0.47, link="B")
    r = auto_reject_reason(link, {"add_link": 0.5})
    assert r == "confidence 0.47 below 0.5" and reason_kind(r) == "below floor"
    assert auto_reject_reason(_prop("add_link", "A/x.md", 0.5, link="B"), {"add_link": 0.5}) == ""     # exactly at the floor stays
    assert auto_reject_reason(link, {"move": 0.9}) == "" and auto_reject_reason(link, {}) == "" and auto_reject_reason(link) == ""


def test_scopes_name_the_pattern_of_each_action():
    from gardener.decisions import scopes
    assert scopes(_prop("add_link", "Articles/Sub/Deep/x.md", link="Bob")) == ["add_link|link:bob"]     # the value, not where the note lives
    assert scopes(_prop("add_tag", "x.md", tag="temporal")) == ["add_tag|tag:temporal"]
    assert scopes(_prop("rename_tag", "A/x.md", old="a", new="b")) == ["rename_tag|a->b"]
    assert scopes(_prop("move", "inbox/x.md", to="Projects/Paid Once/x.md")) == ["move|to:Projects/Paid Once"]
    assert scopes(_prop("set_frontmatter", "A/x.md", set={}))[0] == "set_frontmatter|folder:A"


def _rec(store, action, target, status, **payload):
    p = _prop(action, f"{target}", 0.7, **payload); p.status = status
    p.id = f"{action}:{target}:{status}:{len(store.db.execute('select * from decisions').fetchall())}"
    store.record([p])


def test_a_pattern_is_learned_after_n_human_rejections_and_lifted_by_one_approval(tmp_path):
    from gardener.decisions import auto_reject_reason
    cfg = DriftConfig(no_llm_folders=["Payroll"])
    st = DecisionStore(str(tmp_path / "s.db"))
    for i in range(2):                                                                             # two separate reviews rejected links to "Dup"
        _rec(st, "add_link", f"Articles/n{i}.md", "rejected", link="Dup"); time.sleep(0.01)
    probe = _prop("add_link", "Elsewhere/new.md", 0.9, link="Dup")
    assert auto_reject_reason(probe, None, st.scope_counts(cfg), 3) == ""                          # 2 rejections: not yet
    _rec(st, "add_link", "Articles/n9.md", "rejected", link="Dup")
    reason = auto_reject_reason(probe, None, st.scope_counts(cfg), 3)
    assert reason.startswith("learned: 3 similar rejected, none approved (add_link|link:dup)")
    assert auto_reject_reason(probe, None, st.scope_counts(cfg), 0) == ""                          # off unless configured
    assert auto_reject_reason(_prop("add_link", "Articles/p.md", 0.9, link="Other"), None, st.scope_counts(cfg), 3) == ""   # other links unaffected
    _rec(st, "add_link", "Articles/ok.md", "approved", link="Dup")
    assert auto_reject_reason(probe, None, st.scope_counts(cfg), 3) == ""                          # one approval lifts it


def test_one_bulk_reject_is_one_rejection_not_one_per_note(tmp_path):
    from gardener.decisions import auto_reject_reason
    cfg = DriftConfig()
    st = DecisionStore(str(tmp_path / "s.db"))
    batch = []
    for i in range(25):                                                                            # one click rejected "add #x" on 25 notes
        p = _prop("add_tag", f"A/n{i}.md", 0.7, tag="meeting-notes"); p.status = "rejected"; p.id = f"tag:A/n{i}.md#meeting-notes"
        batch.append(p)
    st.record(batch)
    assert st.scope_counts(cfg)["add_tag|tag:meeting-notes"] == (1, 0)
    assert auto_reject_reason(_prop("add_tag", "A/other.md", 0.9, tag="meeting-notes"), None, st.scope_counts(cfg), 3) == ""
    assert auto_reject_reason(_prop("add_tag", "A/other.md", 0.9, tag="kubernetes"), None, st.scope_counts(cfg), 3) == ""


def test_learning_ignores_private_folder_rejections_and_stale_ones(tmp_path):
    from gardener.decisions import auto_reject_reason
    cfg = DriftConfig(no_llm_folders=["Payroll"])
    st = DecisionStore(str(tmp_path / "s.db"))
    for i in range(5):
        _rec(st, "set_frontmatter", f"Payroll/n{i}.md", "rejected", set={"status": "current"})    # the automatic private-folder rejections
    for i in range(5):
        _rec(st, "add_link", f"Articles/s{i}.md", "auto_rejected", link=f"T{i}")                  # unanswered, not a judgment
    assert st.scope_counts(cfg) == {}
    assert auto_reject_reason(_prop("set_frontmatter", "Payroll/new.md", 1.0, set={}), None, st.scope_counts(cfg), 3) == ""


def test_suppressed_is_logged_once_and_never_permanent_stale_is_permanent_and_release_forgets(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    p = _prop("add_link", "A/x.md", 0.4, link="B")
    assert len(st.record_suppressed([(p, "confidence 0.4 below 0.5")])) == 1
    assert st.record_suppressed([(p, "confidence 0.41 below 0.5")]) == []                        # same proposal, same kind: not logged again
    assert len(st.record_suppressed([(p, "learned: 3 similar rejected, none approved (x)")])) == 1   # a different kind is
    assert st.rejected() == set() and len(st.suppressed()) == 2
    stale = _prop("add_link", "A/y.md", 0.9, link="C"); stale.status = "auto_rejected"
    st.record([stale])
    assert reject_key(stale) in st.rejected()                                                    # stale = never proposed again
    assert st.release("add_link:A/y") == 1 and st.rejected() == set()
    assert st.release("add_link|link:b") == 2                                                    # by scope text too
    with pytest.raises(ValueError):
        st.release("a")


def test_an_older_state_db_gains_the_new_columns(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("create table decisions(key text, action text, decision text, ts real)")
    db.execute("insert into decisions values ('link:a->b', 'add_link', 'approved', 1.0)")
    db.commit(); db.close()
    st = DecisionStore(path)
    p = _prop("add_link", "A/x.md", 0.9, link="B"); p.status = "approved"
    st.record([p])
    assert st.stats() == [("add_link", 2, 0, 0)] and st.stats_extra()["add_link"]["min_conf"] == 0.9    # old row has no confidence: ignored


async def test_approve_cli_stats_suppressed_and_release(tmp_path, capsys):
    from gardener import approve
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    st.record_suppressed([(_prop("add_link", "A/x.md", 0.4, link="B"), "confidence 0.4 below 0.5")])
    ok = _prop("add_link", "A/y.md", 0.8, link="C"); ok.status = "approved"
    st.record([ok]); st.close()
    await approve.main(["stats", "--state", path])
    out = capsys.readouterr().out
    assert "suppressed" in out and "min conf" in out and "add_link" in out and "0.80" in out
    await approve.main(["suppressed", "--state", path])
    out = capsys.readouterr().out
    assert "link:A/x.md" in out and "confidence 0.4 below 0.5" in out and "1 suppressed" in out
    await approve.main(["release", "add_link:A/x", "--state", path])
    assert "released 1 row(s)" in capsys.readouterr().out
    await approve.main(["release", "x", "--state", path])
    assert "at least 3 characters" in capsys.readouterr().out
    await approve.main(["suppressed", "--state", path])
    assert "nothing suppressed" in capsys.readouterr().out


async def test_workflow_drops_below_floor_proposals_before_asking_and_logs_them(tmp_path):
    v, state = tmp_path / "v", str(tmp_path / "state.db")
    v.mkdir()
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")                              # status default -> set_frontmatter at 0.8
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, approval_timeout_days=1,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}), auto_reject_below={"set_frontmatter": 0.9})
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow],
                          activities=[a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.auto_reject_activity]):
            res = await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            assert res == []                                                           # nothing reached an approval
            await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    st = DecisionStore(state)
    rows = st.suppressed()
    assert len(rows) == 1 and rows[0][1] == "set_frontmatter" and rows[0][2] == "confidence 0.8 below 0.9"   # logged once, not twice
    assert st.rejected() == set()                                                      # and not remembered as rejected


async def _stale_run(tmp_path, reject_expired):
    v, state = tmp_path / "v", str(tmp_path / "state.db")
    v.mkdir(exist_ok=True)
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, approval_timeout_days=1, reject_expired=reject_expired,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}))
    acts = [a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity,
            a.clear_pending_activity, a.record_decisions_activity]
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow], activities=acts):
            h = await start_plan(env, inp)
            assert [p.id for p in await h.query(ApprovalWorkflow.pending)] == ["fm:a.md"]
            await asyncio.wait_for(h.result(), 60)                                     # nobody answers: the timeout passes (time skipping)
            again = await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    return state, again


async def test_unanswered_proposals_are_rejected_for_good_when_configured(tmp_path):
    state, again = await _stale_run(tmp_path, True)
    st = DecisionStore(state)
    assert st.stats_extra()["set_frontmatter"]["auto_rejected"] == 1 and len(st.rejected()) == 1
    assert again == []                                                                 # never proposed again


async def test_unanswered_proposals_come_back_by_default(tmp_path):
    state, again = await _stale_run(tmp_path, False)
    assert DecisionStore(state).rejected() == set() and [p.id for p in again] == ["fm:a.md"]


def test_a_link_the_judge_kept_carries_the_marker_that_auto_approve_requires():
    from gardener.llm import Verdict, apply_verdicts
    from gardener.decisions import auto_ok
    from gardener.models import Note
    a, b = Note("a.md", "a"), Note("b.md", "b")
    prop = Proposal("link:a.md->b", "add_link", "a.md", "r", {"link": "b"}, 0.95)
    kept = apply_verdicts([a, b], [prop], {"a.md": [Verdict("b", True, "same project", 5)]})
    assert kept[0].payload["judged"] is True and auto_ok(kept[0], ["add_link"])
    assert not auto_ok(prop, ["add_link"])                                                   # a link no judge looked at


def test_private_rejections_are_remembered_but_never_learned(tmp_path):
    from gardener.decisions import auto_reject_reason
    cfg = DriftConfig(no_llm_folders=["Journal"])
    st = DecisionStore(str(tmp_path / "s.db"))
    for i in range(3):                                                                       # public note linking to a private one: hidden by link_path
        p = _prop("add_link", f"Projects/n{i}.md", 0.9, link="Secret diary", link_path="Journal/Secret diary.md")
        p.status = "private_rejected"; p.id = f"link:{i}"
        st.record([p])
    assert len(st.rejected()) == 3                                                           # still never proposed again
    assert st.scope_counts(cfg) == {}
    assert auto_reject_reason(_prop("add_link", "Projects/new.md", 0.9, link="Z"), None, st.scope_counts(cfg), 3) == ""


def test_release_matches_exact_scopes_and_keys_not_substrings_and_can_dry_run(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    for name, link in (("a", "ai"), ("b", "airflow"), ("c", "café")):
        p = _prop("add_link", f"A/{name}.md", 0.9, link=link); p.status = "rejected"; p.id = f"link:{name}"
        st.record([p])
    for bad in ("add", "add_link", "ai", "  x "):
        with pytest.raises(ValueError):
            st.release(bad)
    assert st.release("add_link|link:ai", dry_run=True) == 1 and len(st.rejected()) == 3      # dry run removes nothing; "airflow" not matched
    assert st.release("add_link|link:ai") == 1 and len(st.rejected()) == 2
    assert st.release("add_link|link:café") == 1                                              # non-ASCII scopes match
    assert st.release("link:b") == 1 and st.rejected() == set()
