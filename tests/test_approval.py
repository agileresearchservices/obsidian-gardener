"""Planning and approval are separate workflows: an undecided proposal never blocks the next planning run, and is never
proposed twice while it waits."""
import asyncio, time
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener.decisions import DecisionStore
from gardener.models import DriftConfig, Proposal, ReorgInput
from gardener.workflows import SLOW_QUEUE, ApplyBatchesWorkflow, ApprovalWorkflow, Decision, ReorgPlanWorkflow
from tests.helpers import approval

ACTS = [a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity,
        a.clear_pending_activity, a.record_decisions_activity]


def setup(tmp_path):
    v = tmp_path / "v"; v.mkdir()
    for n in ("a", "b"):
        (v / f"{n}.md").write_text(f"---\ntitle: {n}\n---\nbody\n")
    state = str(tmp_path / "state.db")
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, approval_timeout_days=3,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}))
    return v, state, inp


async def plan(env, inp, wid):
    """Run a planning workflow to completion WITHOUT unlocking time skipping (execute_workflow would, and the test server
    would then jump straight past the 3-day approval timer of the earlier approval)."""
    from temporalio.client import WorkflowExecutionStatus
    h = await env.client.start_workflow(ReorgPlanWorkflow.run, inp, id=wid, task_queue=SLOW_QUEUE)
    for _ in range(200):
        if (await h.describe()).status == WorkflowExecutionStatus.COMPLETED:  # a plain handle's result() keeps time skipping locked
            return await env.client.get_workflow_handle(wid, result_type=list[Proposal]).result()
        await asyncio.sleep(0.05)
    raise AssertionError(f"{wid} did not complete")


async def env_or_skip():
    try:
        return await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))


async def test_second_run_is_not_blocked_and_proposes_nothing_twice(tmp_path):
    v, state, inp = setup(tmp_path)
    env = await env_or_skip()
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow], activities=ACTS):
            first = await plan(env, inp, "plan-1")
            assert sorted(p.id for p in first) == ["fm:a.md", "fm:b.md"]
            ap = await approval(env, "plan-1")
            for _ in range(100):                                              # still waiting for a decision...
                if len(await ap.query(ApprovalWorkflow.pending)) == 2:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("approval never showed its proposals")
            second = await plan(env, inp, "plan-2")
            assert second == []                                               # ...yet the next run completes, with nothing duplicated
            (v / "c.md").write_text("---\ntitle: c\n---\nnew note\n")
            third = await plan(env, inp, "plan-3")
            assert [p.id for p in third] == ["fm:c.md"]                       # a genuinely new proposal still gets through
            await ap.signal(ApprovalWorkflow.decide, Decision(["fm:a.md", "fm:b.md"], True))
            await ap.result()
            store = DecisionStore(state)
            assert {k.split("#")[0] for k in store.pending_keys(3)} == {"fm:c.md"}   # plan-1's entries cleared once decided
            store.close()
            await (await approval(env, "plan-3")).terminate()


def test_a_lost_approval_hides_its_proposals_only_until_the_approval_timeout(tmp_path):
    store = DecisionStore(str(tmp_path / "s.db"))
    p = Proposal("fm:a.md", "set_frontmatter", "a.md", "r", {"set": {"status": "current"}})
    store.add_pending([p], "wf-1")
    assert store.pending_keys(3)
    store.db.execute("update pending set ts=?", (time.time() - 4 * 86400,))   # the approval was terminated four days ago
    assert store.pending_keys(3) == set()
    store.add_pending([p], "wf-2"); store.add_pending([p], "wf-2")           # idempotent under activity retries
    assert store.db.execute("select count(*) from pending where wf='wf-2'").fetchone()[0] == 1
    store.close()
