from __future__ import annotations
from dataclasses import dataclass, field
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from .decisions import FLOORS, JUDGED_OUT, skip_reason
    from .privacy import is_hidden
    from .activities import (apply_batch_activity, apply_snapshotted_batch_activity, cancel_judge_batch_activity, collect_judge_batch_activity,
                             conflicts_activity, detect_changes_activity, filter_rejected_activity, index_vault_activity,
                             judge_batch_status_activity, log_run_activity, log_would_apply_activity, mark_seen_activity, plan_frontmatter_activity,
                             plan_links_activity, plan_propagation_activity, plan_reorg_activity, plan_tags_activity,
                             record_applied_activity, record_event_activity, record_skipped_activity, resolve_input_activity,
                             settle_activity, snapshot_activity, submit_judge_batch_activity,)
    from .models import DriftConfig, PropagationPlan, Proposal, ReorgInput
    from . import attributes

SLOW_QUEUE = "gardener-slow"
LLM_QUEUE = "gardener-llm"  # served by workers that hold the Anthropic credentials
WRITE_QUEUE = "gardener-write"  # served only by the control laptop: the single writer
# No activity retries forever: a stuck one would silently wedge its schedule (overlap SKIP).
PLAN_RETRY = RetryPolicy(maximum_attempts=3)
WRITE_RETRY = RetryPolicy(maximum_attempts=5)


@workflow.defn
class ReorgPlanWorkflow:
    """One run of one job (reorg, links, frontmatter, tags or propagate): plan, decide every proposal by the rule in
    decisions.py, apply what passes in snapshotted batches (`<this id>-apply`) and log the rest. Nobody is asked."""

    async def _state(self, inp: "ReorgInput", fn, *args):
        """An activity on the state DB (skipped when the run has none)."""
        if not inp.state_path:
            return None
        return await workflow.execute_activity(
            fn, args=[inp.state_path, *args], task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=5), retry_policy=PLAN_RETRY)

    async def _event(self, inp: "ReorgInput", text: str) -> None:
        workflow.logger.warning(text)
        await self._state(inp, record_event_activity, text)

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
        if failed:  # silent degradation otherwise: new notes get no vectors, reorg and links lose evidence
            await self._event(inp, f"{failed} note(s) were indexed without embeddings. Is Ollama running? Similar-note "
                                   "evidence and semantic search are degraded until it is (they retry on the next run).")

    async def _propagate(self, inp: "ReorgInput") -> "PropagationPlan":
        if not inp.state_path:
            raise ApplicationError("propagate mode needs state_path", non_retryable=True)
        cfg = inp.config or DriftConfig()
        changed = await workflow.execute_activity(
            detect_changes_activity, args=[inp.vault_path, cfg, inp.state_path, inp.propagate_include_existing, inp.propagate_quiet_minutes, inp.propagate_max_notes],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        if not changed:
            return PropagationPlan([], {})
        await self._index(inp)
        return await workflow.execute_activity(
            plan_propagation_activity,
            args=[inp.vault_path, cfg, changed, inp.search_backend, inp.sqlite_path, inp.ollama_url, inp.embed_model,
                  inp.min_score, inp.llm_model, workflow.now().strftime("%Y-%m-%d")],
            task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=30), retry_policy=RetryPolicy(maximum_attempts=2))

    async def _plan(self, inp: "ReorgInput") -> list["Proposal"]:
        cfg = inp.config or DriftConfig()
        if inp.mode == "links":
            await self._index(inp)
            props = await workflow.execute_activity(
                plan_links_activity, args=[inp.vault_path, cfg, inp.min_score, inp.max_links_per_note,
                                           inp.search_backend, inp.sqlite_path, inp.ollama_url, inp.embed_model, inp.state_path],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=30), retry_policy=PLAN_RETRY)
            floor = {**FLOORS, **inp.min_confidence}["add_link"]
            worth = [p for p in props if p.confidence >= floor] if "add_link" in inp.actions else []
            if inp.llm_model and worth:   # only links that could be applied are sent to Claude
                judged = await self._judge(inp, worth)
                kept = {p.id for p in judged}
                out = [p for p in worth if p.id not in kept and not is_hidden(p, cfg)]
                if out:  # remembered for a while, so the same pairs do not fill the per-run slots forever
                    await self._state(inp, record_skipped_activity, out, [JUDGED_OUT] * len(out), False)
                asked = {p.id for p in worth}
                return judged + [p for p in props if p.id not in asked]
            return props
        if inp.mode == "frontmatter":
            return await workflow.execute_activity(
                plan_frontmatter_activity, args=[inp.vault_path, cfg],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        await self._index(inp)
        if inp.mode == "tags":
            return await workflow.execute_activity(
                plan_tags_activity, args=[inp.vault_path, cfg, inp.sqlite_path, inp.state_path],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)
        return await workflow.execute_activity(  # index for similar-note evidence; state for the pre-cap skip
            plan_reorg_activity, args=[inp.vault_path, inp.rules_note, cfg, inp.sqlite_path, inp.state_path],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=PLAN_RETRY)

    @workflow.run
    async def run(self, inp: ReorgInput) -> list["Proposal"]:
        try:
            return await self._run(inp)
        except (ActivityError, ApplicationError, ChildWorkflowError):
            workflow.logger.error("%s: run failed", inp.mode)
            raise

    async def _log_run(self, inp: "ReorgInput", cfg: "DriftConfig", props: list["Proposal"]) -> None:
        outcomes: dict[str, int] = {}
        for p in props:
            outcomes[p.status] = outcomes.get(p.status, 0) + 1
        try:
            await workflow.execute_activity(
                log_run_activity, args=[inp.vault_path, cfg, inp.mode, outcomes], task_queue=SLOW_QUEUE,
                start_to_close_timeout=timedelta(minutes=5), retry_policy=RetryPolicy(maximum_attempts=1))
        except ActivityError as e:   # the run's work is done: a log line must not fail it
            workflow.logger.warning("%s: could not write the run's log line: %s", inp.mode, e)

    async def _run(self, inp: "ReorgInput") -> list["Proposal"]:
        """Returns every proposal of this run with what became of it in `status`: applied, would_apply (nothing is being
        written), skipped (by the rule, or refused at write time) or deferred (over the per-run cap, or applying stopped)."""
        if inp.home:  # config.json is read now, not baked into the schedule
            inp = await workflow.execute_activity(
                resolve_input_activity, inp, task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=1), retry_policy=PLAN_RETRY)
        cfg = inp.config or DriftConfig()
        processed: dict[str, str] = {}  # propagate: the source notes judged, marked as seen only once their addenda are dealt with
        if inp.mode == "propagate" and "add_addendum" not in inp.actions:
            props = []                       # turned off: nothing is read for the API and nothing is paid for
        elif inp.mode == "propagate":
            plan = await self._propagate(inp)
            props, processed = plan.proposals, plan.processed
        else:
            props = await self._plan(inp)
        # even with nothing proposed: this is also when notes that are gone are forgotten
        kept = await self._state(inp, filter_rejected_activity, props, inp.vault_path)
        props = props if kept is None else kept
        write = bool(inp.git_dir) and inp.automation == "on"

        chosen: list[Proposal] = []
        skipped: list[Proposal] = []
        reasons: list[str] = []
        taken: dict[str, int] = {}
        for p in sorted(props, key=lambda x: (-x.confidence, x.id)):
            why = "private folder" if is_hidden(p, cfg) else skip_reason(p, inp.actions, inp.min_confidence)
            if why:
                p.status = "skipped"
                skipped.append(p)
                reasons.append(why)
            elif taken.get(p.action, 0) >= inp.auto_max_per_run:
                p.status = "deferred"
            else:
                taken[p.action] = taken.get(p.action, 0) + 1
                p.status = "approved"
                chosen.append(p)
        if skipped:
            await self._state(inp, record_skipped_activity, skipped, reasons, not write)

        results: dict[str, str] = {}
        if chosen and write:
            results = await self._apply(inp, chosen)
            for p in chosen:
                result = results.get(p.id)
                p.status = "deferred" if result is None else "skipped" if result.startswith("skipped") else "applied"
            await self._state(inp, record_applied_activity, [p for p in chosen if p.status == "applied"])
        elif chosen:
            await self._state(inp, log_would_apply_activity, chosen)
            for p in chosen:
                p.status = "would_apply"

        if processed and write:  # --preview and automation "off" leave them unseen, so turning writing on loses nothing
            again = {p.id[len(f"addendum:{p.target}<-"):].rsplit(":", 1)[0] for p in props
                     if p.action == "add_addendum" and (p.status == "deferred" or results.get(p.id, "").startswith(("skipped:changed_since_plan", "skipped:error")))}
            await self._state(inp, mark_seen_activity, {path: h for path, h in processed.items() if path not in again})
        if inp.search_attributes and props:  # filterable in the Temporal UI: job, actions, what became of them
            workflow.upsert_search_attributes([attributes.JOB.value_set(inp.mode), attributes.ACTIONS.value_set(sorted({p.action for p in props})),
                                               attributes.OUTCOMES.value_set(sorted({p.status.replace("_", "-") for p in props}))])
        if workflow.patched("run-log"):
            await self._log_run(inp, cfg, props)
        return props

    async def _apply(self, inp: "ReorgInput", batch: list["Proposal"]) -> dict[str, str]:
        try:
            result = await workflow.execute_child_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(inp.vault_path, inp.git_dir, batch, inp.batch_size, sync_check=inp.sync_check, state_path=inp.state_path,
                           private=(inp.config or DriftConfig()).no_llm_folders),
                id=f"{workflow.info().workflow_id}-apply")
        except ChildWorkflowError:
            await self._event(inp, "applying changes failed; some may be applied. See the worker log and `gardener undo --list`.")
            raise
        if result.halted:
            await self._event(inp, f"applying stopped: {result.halted}")
        return result.results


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
    state_path: str = ""  # where the batch records what it changes, so undo can remember it
    private: list[str] = field(default_factory=list)  # never-send folders: nothing under them is written, not even a link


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
                    apply_snapshotted_batch_activity, args=[inp.git_dir, inp.vault_path, n, batch, inp.state_path, inp.private],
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
