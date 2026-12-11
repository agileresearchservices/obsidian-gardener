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
    assert AUTO_SAFE == {"set_frontmatter"}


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
