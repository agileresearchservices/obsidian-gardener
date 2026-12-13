"""ImportWorkflow: bring new items from a plugin's source into the vault, then run the jobs that file and link them.

The same rule, snapshot, ledger and undo as every other change: list -> (per 20) stage -> place -> apply -> the follow-on jobs.
Meeting text never enters the workflow history (see import_activities)."""
from __future__ import annotations
from dataclasses import dataclass, replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from .activities import (filter_rejected_activity, record_applied_activity, record_event_activity, record_skipped_activity,
                             resolve_input_activity)
    from .decisions import skip_reason
    from .import_activities import (clean_import_activity, list_import_activity, mark_import_run_activity, paused_jobs_activity,
                                    place_import_activity, stage_import_activity)
    from .models import DriftConfig, Proposal, ReorgInput
    from .privacy import is_hidden
    from .workflows import LLM_QUEUE, SLOW_QUEUE, ApplyBatchesWorkflow, ApplyInput, ReorgPlanWorkflow

BATCH = 20
FOLLOW_ON = ("frontmatter", "tags")   # then `links`, which may wait hours for Claude; propagate runs on its own schedule
RETRY = RetryPolicy(maximum_attempts=3)


@dataclass
class ImportInput:
    base: ReorgInput                  # vault, state, snapshots, models, config home: merged with config.json at the start
    source: str
    since: str = ""                   # ISO date; "" = the last week, or since the last good run
    bulk: bool = False                # an import of history: propagate does not treat these notes as news


@workflow.defn
class ImportWorkflow:
    async def _do(self, fn, args, queue: str = SLOW_QUEUE, minutes: int = 5, **kw):
        return await workflow.execute_activity(fn, args=args, task_queue=queue, start_to_close_timeout=timedelta(minutes=minutes),
                                               retry_policy=RETRY, **kw)

    @workflow.run
    async def run(self, inp: ImportInput) -> list[Proposal]:
        base = await self._do(resolve_input_activity, [inp.base])
        try:
            return await self._run(inp, base)
        except (ActivityError, ApplicationError, ChildWorkflowError) as e:
            cause = getattr(e, "cause", None) or e
            await self._do(record_event_activity, [base.state_path, f"import from {inp.source} failed: {cause}"])
            raise

    async def _run(self, inp: ImportInput, base: ReorgInput) -> list[Proposal]:
        if "create_note" not in base.actions:
            return []
        if not (base.git_dir and base.automation == "on"):
            return []   # nothing may be written, so nothing is fetched or sent to Claude (`gardener import --preview` lists)
        cfg = base.config or DriftConfig()
        run = workflow.info().run_id
        slow = {"heartbeat_timeout": timedelta(minutes=2)}
        items = await self._do(list_import_activity, [base, inp.source, inp.since], LLM_QUEUE, 15, **slow)
        ready = [i for i in items if i.ready]
        done: list[Proposal] = []
        handled: set[str] = set()   # ids now in the vault; anything else holds the watermark back and is tried again
        unread, halted = 0, ""
        try:
            for i in range(0, len(ready), BATCH):
                batch = ready[i:i + BATCH]
                ids = await self._do(stage_import_activity, [base.home, inp.source, run, batch], LLM_QUEUE, 30, **slow)
                unread += len(batch) - len(ids)
                props = await self._do(place_import_activity, [base, inp.source, run, ids, inp.bulk], LLM_QUEUE, 30, **slow)
                props, halted = await self._apply(base, cfg, i // BATCH + 1, props)
                done += props
                handled |= {p.payload["source_id"] for p in props if p.status == "applied"}
                if halted:   # a conflict copy or an unsettled sync: write nothing more
                    await self._do(record_event_activity, [base.state_path, f"applying stopped: {halted}"])
                    break
        finally:
            await self._do(clean_import_activity, [base.home, inp.source, run])
        if unread:
            await self._do(record_event_activity, [base.state_path, f"{unread} item(s) from {inp.source} could not be read; tried again later"])
        if handled and not halted:
            await self._follow_on(base)
        pending = [i.date for i in items if i.id not in handled and i.date]
        await self._do(mark_import_run_activity, [base.state_path, inp.source, min(pending, default="")])
        return done

    async def _apply(self, base: ReorgInput, cfg: DriftConfig, batch: int, props: list[Proposal]) -> tuple[list[Proposal], str]:
        halted = ""
        props = await self._do(filter_rejected_activity, [base.state_path, props, base.vault_path])
        chosen, skipped, reasons = [], [], []
        for p in props:
            why = "private folder" if is_hidden(p, cfg) else skip_reason(p, base.actions, base.min_confidence)
            p.status = "skipped" if why else "approved"
            (skipped if why else chosen).append(p)
            reasons += [why] if why else []
        if skipped:
            await self._do(record_skipped_activity, [base.state_path, skipped, reasons, False])
        if chosen:
            result = await workflow.execute_child_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(base.vault_path, base.git_dir, chosen, base.batch_size, sync_check=base.sync_check,
                           state_path=base.state_path, private=cfg.no_llm_folders),
                id=f"{workflow.info().workflow_id}-apply-{batch}")
            for p in chosen:
                outcome = result.results.get(p.id)
                p.status = "deferred" if outcome is None else "skipped" if outcome.startswith("skipped") else "applied"
            await self._do(record_applied_activity, [base.state_path, [p for p in chosen if p.status == "applied"]])
            halted = result.halted
        return props, halted

    async def _follow_on(self, base: ReorgInput) -> None:
        """Run the ordinary jobs now rather than at their next schedule. A failure here does not undo the import."""
        prefix = workflow.info().workflow_id
        paused = await self._do(paused_jobs_activity, [[*FOLLOW_ON, "links"]])
        for mode in [m for m in FOLLOW_ON if m not in paused]:
            try:
                await workflow.execute_child_workflow(ReorgPlanWorkflow.run, replace(base, mode=mode), id=f"{prefix}-{mode}")
            except ChildWorkflowError:
                await self._do(record_event_activity, [base.state_path, f"{mode} after import failed"])
        if "links" in paused:
            return
        # started, not awaited: the next import must not wait for Claude's batch
        await workflow.start_child_workflow(ReorgPlanWorkflow.run, replace(base, mode="links"),
                                            id=f"{prefix}-links-{workflow.info().run_id}", parent_close_policy=workflow.ParentClosePolicy.ABANDON)
