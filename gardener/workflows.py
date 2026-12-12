from __future__ import annotations
import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from temporalio import workflow
from temporalio.workflow import ParentClosePolicy
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from .decisions import AUTO_FLOOR, auto_ok, reject_key, spot_check
    from .slack_notify import is_hidden
    from .activities import (apply_batch_activity, apply_snapshotted_batch_activity, auto_reject_activity, review_rejections_activity, calibrated_floors_activity, log_would_auto_activity, weekly_summary_activity, cancel_judge_batch_activity, clear_pending_activity, collect_judge_batch_activity, filter_pending_activity, register_pending_activity, conflicts_activity, detect_changes_activity, filter_rejected_activity, mark_seen_activity, notify_proposals_activity, notify_result_activity, notify_warning_activity, record_decisions_activity, plan_propagation_activity, index_vault_activity, judge_batch_status_activity, resolve_input_activity,
                             plan_frontmatter_activity, plan_links_activity, plan_reorg_activity, plan_tags_activity,
                             settle_activity, snapshot_activity, submit_judge_batch_activity,)
    from .models import DriftConfig, Proposal, ReorgInput
    from . import attributes

SLOW_QUEUE = "gardener-slow"
LLM_QUEUE = "gardener-llm"  # served by workers that hold the Anthropic credentials
WRITE_QUEUE = "gardener-write"  # served only by the control laptop: the single writer
# No activity retries forever: a stuck one would silently wedge its schedule (overlap SKIP).
PLAN_RETRY = RetryPolicy(maximum_attempts=3)
WRITE_RETRY = RetryPolicy(maximum_attempts=5)
APPLY_QUIET = timedelta(seconds=30)  # no new decision for this long: apply what has been approved


@dataclass
class Decision:
    ids: list[str]
    approve: bool


@dataclass
class ApprovalInput:
    inp: ReorgInput  # already resolved (config.json merged in)
    proposals: list[Proposal]
    auto_ids: list[str] = field(default_factory=list)


@workflow.defn
class ApprovalWorkflow:
    """Owns one batch of proposals: posts them to Slack, waits (durably, days if needed) for `decide` signals (they can
    arrive in chunks), and applies approvals as they come, in snapshotted batches, posting each result. Decisions are recorded
    as they are applied, the rest at the end. (Histories started before "apply-on-decision" apply once, when all are decided.)
    Slack buttons, the CLI and the pending dedupe all use this workflow's id (`<plan id>-approve`)."""

    @workflow.init  # a decision can arrive before run() has started (a slow or restarting worker): it must find the proposals
    def __init__(self, a: ApprovalInput) -> None:
        self._props: dict[str, "Proposal"] = {p.id: p for p in a.proposals}
        self._cfg = a.inp.config

    @workflow.signal
    def decide(self, d: Decision) -> None:
        for i in d.ids:
            p = self._props.get(i)
            if p and p.status == "pending":
                p.status = "approved" if d.approve else "rejected"

    @workflow.query
    def pending(self) -> list["Proposal"]:
        return [p for p in self._props.values() if p.status == "pending"]

    @workflow.query
    def visible(self) -> list["Proposal"]:
        """Pending proposals Slack may show, judged with THIS workflow's own config (a CLI-only never-send folder included)."""
        cfg = self._cfg or DriftConfig()
        return [p for p in self._props.values() if p.status == "pending" and not is_hidden(p, cfg)]

    async def _clear_pending(self, inp: "ReorgInput") -> None:
        if inp.state_path:
            await workflow.execute_activity(
                clear_pending_activity, args=[inp.state_path, workflow.info().workflow_id],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)

    @workflow.run
    async def run(self, a: ApprovalInput) -> list["Proposal"]:
        inp, props, auto = a.inp, a.proposals, a.auto_ids
        # asked before anything is awaited, so a run already open when this shipped keeps its old behaviour throughout
        incremental = workflow.patched("apply-on-decision")
        waiting = [p for p in props if p.status == "pending"]
        notified = False
        if inp.slack_channel and waiting:
            notified = await workflow.execute_activity(
                notify_proposals_activity, args=[inp.config or DriftConfig(), inp.slack_channel, workflow.info().workflow_id, waiting],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
        if notified:
            # Proposals touching never-send folders can't be shown in Slack, so once the post is out they are rejected
            # (remembered, never re-proposed) instead of leaving the visible ones waiting for a CLI decision. If the post
            # failed they stay pending: nothing is rejected unseen.
            for p in self._props.values():
                if p.status == "pending" and is_hidden(p, inp.config or DriftConfig()):
                    p.status = "private_rejected"  # recorded as rejected, but flagged so it is never learned as the user's choice
        if incremental:
            return await self._apply_as_decided(inp, auto)
        try:
            await workflow.wait_condition(
                lambda: not any(p.status == "pending" for p in self._props.values()),
                timeout=timedelta(days=inp.approval_timeout_days))
        except TimeoutError:
            await self._expire(inp)
        approved = [p for p in self._props.values() if p.status == "approved"]
        self._tag_outcomes(inp)
        # Not `finally`: that would also run when Python garbage-collects an abandoned coroutine, and an activity scheduled
        # there can land in whichever workflow happens to be running (seen as a nondeterminism error).
        try:
            await self._record(inp, list(self._props.values()), auto)
            if inp.git_dir and approved:
                await self._apply(inp, approved, f"{workflow.info().workflow_id}-apply")
        except (Exception, asyncio.CancelledError):
            await self._clear_pending(inp)
            raise
        await self._clear_pending(inp)  # decided and applied (or expired): the planner may propose these again
        return approved

    async def _apply_as_decided(self, inp: "ReorgInput", auto: list[str]) -> list["Proposal"]:
        """Apply what is approved as soon as the decisions pause, until nothing is waiting or the approval times out."""
        deadline = workflow.now() + timedelta(days=inp.approval_timeout_days)
        applied: set[str] = set()
        halted, rounds, expired = "", 0, False

        def fresh() -> list["Proposal"]:
            return [p for p in self._props.values() if p.status == "approved" and p.id not in applied]

        def waiting() -> int:
            return sum(p.status == "pending" for p in self._props.values())

        try:
            while True:
                if waiting() and not fresh():
                    try:
                        await workflow.wait_condition(lambda: bool(fresh()) or not waiting(),
                                                      timeout=max(deadline - workflow.now(), timedelta(seconds=1)))
                    except TimeoutError:
                        await self._expire(inp)
                        expired = True
                while waiting():  # a burst of clicks or a group approval lands as one apply
                    left = waiting()
                    try:
                        await workflow.wait_condition(lambda n=left: waiting() != n, timeout=APPLY_QUIET)
                    except TimeoutError:
                        break
                batch = fresh()
                applied.update(p.id for p in batch)
                if batch and inp.git_dir and not halted:
                    rounds += 1
                    await self._record(inp, batch, auto)
                    halted = (await self._apply(inp, batch, f"{workflow.info().workflow_id}-apply-{rounds}")).halted
                elif batch and halted and inp.slack_channel:  # never carry on into a vault that just showed a sync conflict
                    await self._warn(inp, f"{len(batch)} approved proposal(s) were not applied because applying had halted; "
                                          "they can be proposed again once the conflict is resolved.")
                if expired or not (waiting() or fresh()):
                    break
            self._tag_outcomes(inp)
            await self._record(inp, list(self._props.values()), auto)  # in one call: a bulk rejection counts once
        except (Exception, asyncio.CancelledError):
            await self._clear_pending(inp)
            raise
        await self._clear_pending(inp)
        return [p for p in self._props.values() if p.status == "approved"]

    async def _expire(self, inp: "ReorgInput") -> None:
        stale = inp.reject_expired and workflow.patched("reject-expired") and (  # patched: approvals stay open for days across deploys
            inp.automation == "on" or not workflow.patched("reject-expired-needs-automation"))
        gone = 0
        for p in self._props.values():
            if p.status == "pending":
                p.status = "auto_rejected" if stale else "expired"  # stale: rejected for good (recorded), not proposed again
                gone += stale
        if gone and inp.slack_channel:
            await workflow.execute_activity(
                notify_warning_activity, args=[inp.slack_channel, workflow.info().workflow_id,
                                               f"{gone} proposal(s) with no decision for {inp.approval_timeout_days} days were auto-rejected", "info"],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)

    def _tag_outcomes(self, inp: "ReorgInput") -> None:
        if inp.search_attributes and workflow.patched("search-attrs"):  # patched: approvals stay open for days across deploys
            decided = sorted({"approved" if p.status == "approved" else "rejected" if p.status in ("rejected", "private_rejected") else p.status
                              for p in self._props.values()} - {"pending"})
            workflow.upsert_search_attributes([attributes.OUTCOMES.value_set(decided)])

    async def _record(self, inp: "ReorgInput", props: list["Proposal"], auto: list[str]) -> None:
        if inp.state_path:
            await workflow.execute_activity(
                record_decisions_activity, args=[inp.state_path, props, auto],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)

    async def _warn(self, inp: "ReorgInput", text: str) -> None:
        await workflow.execute_activity(
            notify_warning_activity, args=[inp.slack_channel, workflow.info().workflow_id, text],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)

    async def _apply(self, inp: "ReorgInput", batch: list["Proposal"], child_id: str) -> "ApplyResult":
        try:
            result = await workflow.execute_child_workflow(
                ApplyBatchesWorkflow.run, ApplyInput(inp.vault_path, inp.git_dir, batch, inp.batch_size, sync_check=inp.sync_check),
                id=child_id)
        except ChildWorkflowError:  # say so where the approval was given, then fail as before
            if inp.slack_channel and workflow.patched("apply-failed-notice"):
                await self._warn(inp, "applying the approved changes failed; some may be applied. See the worker log and `gardener undo --list`.")
            raise
        if inp.slack_channel:
            await workflow.execute_activity(
                notify_result_activity, args=[inp.slack_channel, workflow.info().workflow_id, result.results, result.halted],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
        return result


@workflow.defn
class ReorgPlanWorkflow:
    """Plans (reorg, links, frontmatter or propagate), then hands the proposals to an `ApprovalWorkflow` and finishes. The
    wait for decisions lives there, so an undecided proposal never blocks the next scheduled planning run."""

    async def _judge(self, inp: "ReorgInput", props: list["Proposal"]) -> list["Proposal"]:
        cfg = inp.config or DriftConfig()
        handle = await workflow.execute_activity(
            submit_judge_batch_activity, args=[inp.vault_path, cfg, props, inp.llm_model, inp.llm_cache_path], task_queue=LLM_QUEUE,
            start_to_close_timeout=timedelta(minutes=5), retry_policy=RetryPolicy(maximum_attempts=2))
        if handle is None and not inp.llm_cache_path:
            return props  # nothing to judge
        if handle is not None:
            deadline = workflow.now() + timedelta(hours=inp.batch_max_wait_hours)
            while True:  # durable polling: survives worker restarts, holds no thread
                status = await workflow.execute_activity(
                    judge_batch_status_activity, handle.batch_id, task_queue=LLM_QUEUE,
                    start_to_close_timeout=timedelta(minutes=2), retry_policy=RetryPolicy(maximum_attempts=5))
                if status == "ended":
                    break
                if workflow.now() >= deadline:
                    await workflow.execute_activity(  # stop paying for it; cached verdicts still apply, the rest stays '(unjudged)'
                        cancel_judge_batch_activity, handle.batch_id, task_queue=LLM_QUEUE,
                        start_to_close_timeout=timedelta(minutes=2), retry_policy=RetryPolicy(maximum_attempts=2))
                    handle = None
                    break
                await workflow.sleep(timedelta(minutes=inp.batch_poll_minutes))
        return await workflow.execute_activity(
            collect_judge_batch_activity,
            args=[inp.vault_path, cfg, props, handle, inp.llm_min_value, inp.llm_cache_path, inp.llm_model],
            task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=RetryPolicy(maximum_attempts=3))

    async def _index(self, inp: "ReorgInput") -> None:
        """Re-sync the search index before planning (a brand-new note has no vectors until it is indexed). A locked or broken
        index must not stop a run: plan with the index as it is."""
        if inp.search_backend != "sqlite" or not inp.sqlite_path:
            return
        try:
            stats = await workflow.execute_activity(
                index_vault_activity, args=[inp.vault_path, inp.config or DriftConfig(), inp.sqlite_path, inp.ollama_url, inp.embed_model],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(hours=1), heartbeat_timeout=timedelta(minutes=5),
                retry_policy=PLAN_RETRY)
        except ActivityError as e:
            workflow.logger.warning("re-index failed, planning with the existing index: %s", e)
            return
        failed = (stats or {}).get("embed_failed", 0)
        if failed and inp.slack_channel:  # silent degradation otherwise: new notes get no vectors, reorg and links lose evidence
            await workflow.execute_activity(
                notify_warning_activity, args=[inp.slack_channel, workflow.info().workflow_id,
                                               f"{failed} note(s) were indexed without embeddings. Is Ollama running? Similar-note "
                                               "evidence and semantic search are degraded until it is (they retry on the next run)."],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)

    async def _propagate(self, inp: "ReorgInput") -> list["Proposal"]:
        if not inp.state_path:
            raise ApplicationError("propagate mode needs state_path", non_retryable=True)
        cfg = inp.config or DriftConfig()
        changed = await workflow.execute_activity(
            detect_changes_activity, args=[inp.vault_path, cfg, inp.state_path, inp.propagate_include_existing, inp.propagate_quiet_minutes, inp.propagate_max_notes],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        if not changed:
            return []
        await self._index(inp)
        plan = await workflow.execute_activity(
            plan_propagation_activity,
            args=[inp.vault_path, cfg, changed, inp.search_backend, inp.sqlite_path, inp.ollama_url, inp.embed_model,
                  inp.min_score, inp.llm_model, workflow.now().strftime("%Y-%m-%d")],
            task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=30), retry_policy=RetryPolicy(maximum_attempts=2))
        await workflow.execute_activity(  # proposals are now durable in this workflow: don't re-propose these changes
            mark_seen_activity, args=[inp.state_path, plan.processed],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=5), retry_policy=PLAN_RETRY)
        return plan.proposals

    @workflow.run
    async def run(self, inp: ReorgInput) -> list["Proposal"]:
        """Returns the proposals handed to the approval workflow (`<this id>-approve`)."""
        if inp.home:  # config.json is read now, not baked into the schedule
            inp = await workflow.execute_activity(
                resolve_input_activity, inp, task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=1), retry_policy=PLAN_RETRY)
        if inp.mode == "links":
            await self._index(inp)
            props = await workflow.execute_activity(
                plan_links_activity, args=[inp.vault_path, inp.config or DriftConfig(),
                                           inp.min_score, inp.max_links_per_note,
                                           inp.search_backend, inp.sqlite_path, inp.ollama_url, inp.embed_model, inp.state_path, float(inp.approval_timeout_days)],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=30), retry_policy=PLAN_RETRY)
            if inp.llm_model and props:
                props = await self._judge(inp, props)
        elif inp.mode == "propagate":
            props = await self._propagate(inp)
        elif inp.mode == "frontmatter":
            props = await workflow.execute_activity(
                plan_frontmatter_activity, args=[inp.vault_path, inp.config or DriftConfig()],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        elif inp.mode == "tags":
            await self._index(inp)
            props = await workflow.execute_activity(
                plan_tags_activity, args=[inp.vault_path, inp.config or DriftConfig(), inp.sqlite_path, inp.state_path, float(inp.approval_timeout_days)],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        else:
            await self._index(inp)
            reorg_args = [inp.vault_path, inp.rules_note, inp.config or DriftConfig()]
            reorg_args += [inp.sqlite_path, inp.state_path, float(inp.approval_timeout_days)]  # index for similar-note evidence; state for the pre-cap skip
            props = await workflow.execute_activity(
                plan_reorg_activity, args=reorg_args,
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        suppressed_kinds: list[str] = []
        if inp.state_path and props:
            props = await workflow.execute_activity(
                filter_rejected_activity, args=[inp.state_path, props],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
            if props:  # still waiting in an earlier run's approval: don't propose it twice (and don't be blocked by it)
                props = await workflow.execute_activity(
                    filter_pending_activity, args=[inp.state_path, props, float(inp.approval_timeout_days)],
                    task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
            if props and inp.automation != "off" and (inp.auto_reject_below or inp.auto_reject_learn_after > 0):  # below a floor, or a pattern the user keeps rejecting
                res = await workflow.execute_activity(
                    auto_reject_activity, args=[inp.state_path, inp.config or DriftConfig(), props, inp.auto_reject_below, inp.auto_reject_learn_after,
                                                inp.automation == "dry-run"],
                    task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
                props = res.kept
                suppressed_kinds = list(res.new)
                if res.new and inp.slack_channel:  # counts only: newly dropped ones are announced once, never named
                    await workflow.execute_activity(
                        notify_warning_activity, args=[inp.slack_channel, workflow.info().workflow_id,
                                                       ("would auto-reject (dry-run): " if inp.automation == "dry-run" else "auto-rejected: ")
                                                       + ", ".join(f"{n} {k}" for k, n in sorted(res.new.items()))
                                                       + " (`python -m gardener.approve suppressed` lists them)", "info"],
                        task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
        if not props:
            return []
        floors = dict(inp.auto_approve_min_confidence)
        allowed_actions = list(inp.auto_approve)
        if inp.auto_calibrate and inp.state_path and inp.automation != "off":  # only actions your own decisions have proven, at least at their proven confidence
            proven = await workflow.execute_activity(
                calibrated_floors_activity, args=[inp.state_path, list(inp.auto_approve)],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
            allowed_actions = [a for a in inp.auto_approve if a in proven]
            floors = {**{a: max(proven[a], floors.get(a, AUTO_FLOOR.get(a, 0.0))) for a in proven}}
        auto_all = [] if inp.automation == "off" else [
            p for p in props if not is_hidden(p, inp.config or DriftConfig()) and auto_ok(p, allowed_actions, floors)
            and not spot_check(reject_key(p), inp.auto_spot_check_percent)]
        taken: dict[str, int] = {}
        capped: list[Proposal] = []
        for p in sorted(auto_all, key=lambda x: (-x.confidence, x.id)):  # a per-run cap per action: the rest wait for a human
            if taken.get(p.action, 0) < inp.auto_max_per_run:
                taken[p.action] = taken.get(p.action, 0) + 1
                capped.append(p)
        if inp.automation == "dry-run":                       # log what would have been auto-approved; approve nothing
            if inp.state_path and capped:
                await workflow.execute_activity(
                    log_would_auto_activity, args=[inp.state_path, capped],
                    task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
            capped = []
        auto = [p.id for p in capped]
        for p in props:
            if p.id in auto:
                p.status = "approved"
        if inp.search_attributes:                              # filterable in the Temporal UI: job, actions, what automation did
            outcomes = sorted({*(["auto-approved"] if auto else []), *(["needs-review"] if len(auto) < len(props) else []),
                               *(["suppressed-floor" if "below floor" in k else "suppressed-learned" for k in suppressed_kinds])})
            workflow.upsert_search_attributes([attributes.JOB.value_set(inp.mode), attributes.ACTIONS.value_set(sorted({p.action for p in props})),
                                               attributes.OUTCOMES.value_set(outcomes)])
        approval_id = f"{workflow.info().workflow_id}-approve"
        if inp.state_path:  # registered before the child starts, so the next planning run can't re-propose these in the gap
            await workflow.execute_activity(
                register_pending_activity, args=[inp.state_path, props, approval_id],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)
        await workflow.start_child_workflow(  # started, not awaited: this run ends now, the approval lives on its own
            ApprovalWorkflow.run, ApprovalInput(inp, props, auto), id=approval_id, task_queue=SLOW_QUEUE,
            parent_close_policy=ParentClosePolicy.ABANDON)
        return props
@dataclass
class SummaryInput:
    home: str  # state.db and the Slack channel are read from here when the run starts, so nothing is baked into the schedule
    days: int = 7


@workflow.defn
class WeeklySummaryWorkflow:
    """Posts one count-only Slack line: what the automation did in the last week (auto-approved, suppressed, stale, your decisions)."""

    @workflow.run
    async def run(self, a: SummaryInput) -> str:
        return await workflow.execute_activity(
            weekly_summary_activity, args=[a.home, a.days],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2), retry_policy=PLAN_RETRY)


@dataclass
class ReviewInput:
    home: str
    vault_path: str
    limit: int = 20


@workflow.defn
class ReviewRejectionsWorkflow:
    """Annotates your rejections with a likely gap (opt-in via `review_rejections` in config.json, read when it runs). Runs on the
    queue of the worker that holds the Anthropic key; advice only, it changes nothing."""

    @workflow.run
    async def run(self, a: ReviewInput) -> dict[str, int]:
        return await workflow.execute_activity(
            review_rejections_activity, args=[a.home, a.vault_path, a.limit],
            task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=20), retry_policy=RetryPolicy(maximum_attempts=2))


@dataclass
class ApplyInput:
    vault_path: str
    git_dir: str
    proposals: list[Proposal]
    batch_size: int = 5
    quiet_seconds: float = 30
    settle_poll_seconds: int = 20
    settle_max_polls: int = 30
    sync_check: bool = True


@dataclass
class ApplyResult:
    results: dict[str, str]
    halted: str = ""  # empty = completed; else why it stopped


@workflow.defn
class ApplyBatchesWorkflow:
    """snapshot -> apply batch -> snapshot -> (synced vaults: wait for the sync to settle) -> next batch.
    Halts (never pushes on) if a new conflict copy appears or a synced vault never settles. `sync_check=False` (a local vault)
    skips the wait but still halts on a new conflict copy."""

    def __init__(self) -> None:
        self.done: dict[str, str] = {}

    @workflow.run
    async def run(self, inp: ApplyInput) -> ApplyResult:
        opts = dict(task_queue=WRITE_QUEUE, start_to_close_timeout=timedelta(minutes=5), retry_policy=WRITE_RETRY)
        ps = [p for p in inp.proposals if p.status == "approved"]
        for i in range(0, len(ps), inp.batch_size):
            batch = ps[i:i + inp.batch_size]
            n = i // inp.batch_size + 1
            baseline = await workflow.execute_activity(conflicts_activity, inp.vault_path, **opts)
            if workflow.patched("locked-batch"):  # snapshots and changes in one activity, one batch at a time across runs
                res = await workflow.execute_activity(
                    apply_snapshotted_batch_activity, args=[inp.git_dir, inp.vault_path, n, batch],
                    heartbeat_timeout=timedelta(minutes=2), task_queue=WRITE_QUEUE, retry_policy=WRITE_RETRY,
                    start_to_close_timeout=timedelta(minutes=30))  # waits for other runs, then two whole-vault snapshots
                self.done.update(res)
            else:
                await workflow.execute_activity(snapshot_activity, args=[inp.git_dir, inp.vault_path, f"before batch {n}"], **opts)
                res = await workflow.execute_activity(
                    apply_batch_activity, args=[inp.vault_path, batch],
                    heartbeat_timeout=timedelta(minutes=1), **opts)
                self.done.update(res)
                await workflow.execute_activity(snapshot_activity, args=[inp.git_dir, inp.vault_path, f"after batch {n}"], **opts)
            if not inp.sync_check:  # local-only vault: no sync to wait for, but still catch a conflict copy right away
                now = await workflow.execute_activity(conflicts_activity, inp.vault_path, **opts)  # a cheap scan, not the full settle walk
                new = sorted(set(now) - set(baseline))
                if new:
                    return ApplyResult(self.done, f"conflict copies after batch {n}: {new}")
                continue
            for _ in range(inp.settle_max_polls):
                await workflow.sleep(timedelta(seconds=inp.settle_poll_seconds))
                state, *detail = await workflow.execute_activity(
                    settle_activity, args=[inp.vault_path, baseline, inp.quiet_seconds], **opts)
                if state == "settled":
                    break
                if state == "conflict":
                    return ApplyResult(self.done, f"conflict copies after batch {n}: {detail}")
            else:
                return ApplyResult(self.done, f"the vault sync did not settle after batch {n}")
        return ApplyResult(self.done)
