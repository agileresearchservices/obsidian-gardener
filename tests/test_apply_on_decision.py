"""An approval is applied when it is made, not when the whole run has been decided."""
import asyncio, uuid

from temporalio import activity
from temporalio.worker import Worker

from gardener import activities as a
from gardener.decisions import DecisionStore
from gardener.models import DriftConfig, Proposal
from gardener.workflows import (SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ApprovalInput, ApprovalWorkflow, Decision, ReorgInput)
from test_apply import env_or_skip


def tag(name):
    return Proposal(f"tag:{name}#ai", "add_tag", name, "r", {"tag": "ai", "current": []}, status="pending")


class Run:
    """One ApprovalWorkflow over `n` notes, with Slack faked."""

    def __init__(self, tmp_path, n=3, halt="", **inp):
        self.v, self.state, self.results, self.warnings, self.batches = tmp_path / "v", str(tmp_path / "state.db"), [], [], []
        self.v.mkdir()
        for i in range(n):
            (self.v / f"n{i}.md").write_text(f"note {i}\n")
        self.ps = [tag(f"n{i}.md") for i in range(n)]
        self.halt, self.inp = halt, ReorgInput(str(self.v), git_dir=str(tmp_path / "s.git"), state_path=self.state,
                                               slack_channel="C1", sync_check=False, **inp)

    async def __aenter__(self):
        run = self

        @activity.defn(name="notify_proposals_activity")
        async def post(cfg: DriftConfig, channel: str, wf_id: str, proposals: list[Proposal]) -> bool:
            return True

        @activity.defn(name="notify_result_activity")
        async def result(channel: str, wf_id: str, results: dict[str, str], halted: str) -> bool:
            run.results.append(sorted(results))
            return True

        @activity.defn(name="notify_warning_activity")
        async def warn(channel: str, wf_id: str, text: str, style: str = "warning") -> bool:
            run.warnings.append(text)
            return True

        @activity.defn(name="conflicts_activity")
        async def conflicts(vault_path: str) -> list[str]:
            run.batches.append(1)
            return [] if len(run.batches) % 2 else ([run.halt] if run.halt else [])   # odd call: baseline; even: after the batch

        self.env = await env_or_skip()
        await self.env.__aenter__()
        self.workers = [Worker(self.env.client, task_queue=SLOW_QUEUE, workflows=[ApprovalWorkflow, ApplyBatchesWorkflow],
                               activities=[post, result, warn, a.record_decisions_activity, a.clear_pending_activity]),
                        Worker(self.env.client, task_queue=WRITE_QUEUE, activities=[conflicts, a.apply_snapshotted_batch_activity])]
        for w in self.workers:
            await w.__aenter__()
        self.h = await self.env.client.start_workflow(ApprovalWorkflow.run, ApprovalInput(self.inp, self.ps),
                                                      id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
        return self

    async def __aexit__(self, *exc):
        for w in reversed(self.workers):
            await w.__aexit__(*exc)
        await self.env.__aexit__(*exc)

    async def decide(self, yes, *idx):
        await self.h.signal(ApprovalWorkflow.decide, Decision([self.ps[i].id for i in idx], yes))

    async def applied_batches(self, n):
        """Let the quiet period pass (time skips while we sleep) until `n` result messages were posted."""
        for _ in range(100):
            if len(self.results) >= n:
                return
            await self.env.sleep(10)
            await asyncio.sleep(0.05)
        raise AssertionError(f"expected {n} apply results, got {self.results}")

    def tagged(self):
        return [i for i in range(len(self.ps)) if "ai" in (self.v / f"n{i}.md").read_text()]


async def test_each_approval_applies_without_waiting_for_the_rest(tmp_path):
    async with Run(tmp_path) as run:
        await run.decide(True, 0)
        await run.applied_batches(1)
        assert run.tagged() == [0] and len(await run.h.query(ApprovalWorkflow.pending)) == 2
        await run.decide(True, 1)
        await run.applied_batches(2)
        assert run.tagged() == [0, 1]
        await run.decide(False, 2)
        await run.h.result()
    assert run.results == [[run.ps[0].id], [run.ps[1].id]]
    store = DecisionStore(run.state)
    assert store.scope_counts(DriftConfig())["add_tag|tag:ai"] == (1, 2)    # each decision recorded once
    store.close()


async def test_decisions_made_together_apply_together(tmp_path):
    async with Run(tmp_path) as run:
        await run.decide(True, 0)
        await run.decide(True, 1)
        await run.applied_batches(1)
        await run.decide(False, 2)
        await run.h.result()
    assert run.results == [[run.ps[0].id, run.ps[1].id]]


async def test_a_bulk_rejection_still_counts_as_one(tmp_path):
    async with Run(tmp_path) as run:
        await run.decide(True, 0)
        await run.applied_batches(1)
        await run.decide(False, 1, 2)
        await run.h.result()
    store = DecisionStore(run.state)
    assert store.scope_counts(DriftConfig())["add_tag|tag:ai"] == (1, 1)
    store.close()


async def test_nothing_more_is_applied_after_a_halt(tmp_path):
    async with Run(tmp_path, halt="x 2.md") as run:
        await run.decide(True, 0)
        await run.applied_batches(1)
        await run.decide(True, 1, 2)
        await run.h.result()
    assert run.tagged() == [0] and len(run.results) == 1
    assert len(run.warnings) == 1 and "2 approved proposal(s) were not applied" in run.warnings[0]


async def test_the_timeout_ends_a_run_after_what_was_approved(tmp_path):
    async with Run(tmp_path, approval_timeout_days=1) as run:
        await run.decide(True, 0)
        await run.applied_batches(1)
        await run.env.sleep(2 * 86400)
        approved = await run.h.result()
    assert [p.id for p in approved] == [run.ps[0].id] and run.tagged() == [0]


async def test_a_decision_that_arrives_before_the_first_step_is_not_lost(tmp_path):
    env = await env_or_skip()
    async with env:
        p = tag("n0.md")
        h = await env.client.start_workflow(ApprovalWorkflow.run, ApprovalInput(ReorgInput(str(tmp_path)), [p]),
                                            id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
        await h.signal(ApprovalWorkflow.decide, Decision([p.id], False))        # no worker yet
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ApprovalWorkflow]):
            assert await h.result() == []
