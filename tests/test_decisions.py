import asyncio, uuid
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener.approve import pick_ids, render_groups
from gardener.decisions import AUTO_SAFE, DecisionStore, drop_rejected, group_label, reject_key
from gardener.models import DriftConfig, Proposal
from gardener.workflows import (LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, Decision, ReorgInput, ReorgPlanWorkflow)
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
    assert AUTO_SAFE == {"set_frontmatter", "rename_tag", "add_tag", "add_link", "move", "add_addendum"}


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
    assert auto_ok(_p("add_link", 0.8, link="b"), ["add_link"]) and not auto_ok(_p("add_link", 0.79, link="b"), ["add_link"])
    unjudged = _p("add_link", 1.0, link="b"); unjudged.reason = "B looks related (semantic 0.8) (unjudged)"
    assert not auto_ok(unjudged, ["add_link"])                                                   # the LLM judge never saw it
    assert auto_ok(_p("move", 0.9, to="X/a.md"), ["move"]) and not auto_ok(_p("move", 0.89, to="X/a.md"), ["move"])
    assert auto_ok(_p("add_addendum", 0.9, text="t"), ["add_addendum"]) and not auto_ok(_p("add_addendum", 0.7, text="t"), ["add_addendum"])
    assert not auto_ok(_p("write_taxonomy", 1.0, text="t"), ["write_taxonomy"])                  # creating a note always needs a click
    assert auto_ok(_p("add_tag", 0.7, tag="x"), ["add_tag"], {"add_tag": 0.6})                  # config can lower a floor
    assert auto_ok(_p("set_frontmatter", 0.8, set={}), ["set_frontmatter"])
    assert digest_key(rn) == "renames:high"                                                      # a rename's payload "new" is the new name, not a new tag


def test_digest_keys_group_by_kind_and_tier_not_by_note():
    from gardener.decisions import digest_key, digest_label, key_matches
    l1, l2 = _p("add_link", 0.9, link="b"), _p("add_link", 0.5, link="c")
    l1.target, l2.target = "a.md", "z.md"
    assert digest_key(l1) == digest_key(_p("add_link", 0.95, link="q")) == "links:high" and digest_key(l2) == "links:low"
    assert digest_key(_p("add_tag", 0.99, tag="x", new=True)) == "tags:low"                    # a new tag is never "high"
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
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.settle_activity]):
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
        (v / f"Other/m{i}.md").write_text("---\ntags: [meeting, team]\n---\nx\n")
    (v / "Other/v.md").write_text("---\ntags: [meetings, team]\n---\nx\n")                  # -> rename_tag meetings->meeting (0.9, opted in)
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="tags", approval_timeout_days=1, search_backend="local", sync_check=False,
                     git_dir=str(tmp_path / "s.git"), auto_approve=["rename_tag"])
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_tags_activity]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.settle_activity]):
            h = await start_plan(env, inp)
            pend = await h.query(ApprovalWorkflow.pending)
            assert [(p.action, p.payload["tag"]) for p in pend] == [("add_tag", "acme")]    # the rename was approved without asking
            await h.signal(ApprovalWorkflow.decide, Decision([pend[0].id], True))
            approved = await asyncio.wait_for(h.result(), 30)
    assert sorted(p.action for p in approved) == ["add_tag", "rename_tag"]
    assert "tags: [meeting, team]" in (v / "Other/v.md").read_text() and "acme" in (v / "Cust/new.md").read_text()
