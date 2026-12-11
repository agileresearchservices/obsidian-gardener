from __future__ import annotations
from dataclasses import dataclass, field, replace
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from .decisions import AUTO_SAFE
    from .slack_notify import is_hidden
    from .activities import (apply_batch_activity, collect_judge_batch_activity, conflicts_activity, detect_changes_activity, filter_rejected_activity, mark_seen_activity, notify_proposals_activity, notify_result_activity, record_decisions_activity, plan_propagation_activity, index_vault_activity, judge_batch_status_activity,
                             judge_links_activity, plan_frontmatter_activity, plan_links_activity, plan_reorg_activity, run_drift_scan,
                             settle_activity, snapshot_activity, submit_judge_batch_activity, write_report)
    from .models import DriftConfig, Proposal

SLOW_QUEUE = "gardener-slow"
LLM_QUEUE = "gardener-llm"  # served by workers that hold the Anthropic credentials
WRITE_QUEUE = "gardener-write"  # served only by the control laptop: the single writer


@dataclass
class DriftInput:
    vault_path: str
    report_dir: str
    config: DriftConfig | None = None


@workflow.defn
class DriftDetectorWorkflow:
    """Read-only. Scans the vault, writes a report outside it, returns the report path."""

    @workflow.run
    async def run(self, inp: DriftInput) -> str:
        report = await workflow.execute_activity(
            run_drift_scan,
            args=[inp.vault_path, inp.config or DriftConfig()],
            task_queue=SLOW_QUEUE,
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        stamp = workflow.now().strftime("%Y%m%d-%H%M%S")
        return await workflow.execute_activity(
            write_report,
            args=[report, inp.report_dir, stamp],
            task_queue=SLOW_QUEUE,
            start_to_close_timeout=timedelta(minutes=1),
        )


@dataclass
class ReorgInput:
    vault_path: str
    rules_note: str = "Folder Rules.md"
    config: DriftConfig | None = None
    approval_timeout_days: int = 14
    git_dir: str = ""  # set to also apply approved moves in batches
    batch_size: int = 5
    mode: str = "reorg"  # reorg | links | frontmatter | propagate
    min_score: float | None = None  # None = the search backend's default (sqlite 0.45)
    max_links_per_note: int = 5
    search_backend: str = "sqlite"  # sqlite is the search backend; "local" is an in-memory test double
    sqlite_path: str = "~/.gardener/index.db"  # index file; keep it outside the vault
    ollama_url: str = "http://localhost:11434"  # embeddings via Ollama; if unreachable the index degrades to FTS5-only (and retries)
    embed_model: str = "nomic-embed-text"
    llm_model: str = ""  # set (e.g. "claude-haiku-5-5") to have Claude judge each link proposal; "" = heuristics only
    llm_mode: str = "batch"  # batch = Message Batches (50% cheaper, usually < 1h, durable polling) | sync = one request per note
    batch_poll_minutes: int = 5
    batch_max_wait_hours: int = 25  # batches expire after 24h; give up (keep heuristics) shortly after
    llm_min_value: int = 4
    state_path: str = ""  # durable state DB outside the vault: propagation baseline, rejected proposals, decision log ("" = none)
    slack_channel: str = ""  # channel id, or a member id (U...) for a DM; "" = no Slack notifications (tokens come from the environment, never from here)
    auto_approve: list[str] = field(default_factory=list)  # action names approved without asking; only mechanical ones are honoured (decisions.AUTO_SAFE)
    sync_check: bool = True  # False for a vault that is not on iCloud/Dropbox: skip the quiet-period wait between batches (a conflict-copy check still runs)
    propagate_quiet_minutes: int = 10  # propagate mode: skip notes edited more recently than this (autosave)
    propagate_max_notes: int = 20  # propagate mode: at most this many changed notes (API calls) per run
    propagate_include_existing: bool = False  # propagate mode: treat every note as changed on the very first run
    llm_cache_path: str = ""  # verdict cache file (outside the vault); "" = judge every pair every run


@dataclass
class Decision:
    ids: list[str]
    approve: bool


@workflow.defn
class ReorgPlanWorkflow:
    """Plans moves, then waits (durably, days if needed) for `decide` signals.
    Approvals can arrive in chunks. Returns approved proposals; applying is step 5."""

    def __init__(self) -> None:
        self._props: dict[str, "Proposal"] = {}

    @workflow.signal
    def decide(self, d: Decision) -> None:
        for i in d.ids:
            p = self._props.get(i)
            if p and p.status == "pending":
                p.status = "approved" if d.approve else "rejected"

    @workflow.query
    def pending(self) -> list["Proposal"]:
        return [p for p in self._props.values() if p.status == "pending"]

    async def _judge(self, inp: "ReorgInput", props: list["Proposal"]) -> list["Proposal"]:
        cfg = inp.config or DriftConfig()
        if inp.llm_mode != "batch":
            return await workflow.execute_activity(
                judge_links_activity, args=[inp.vault_path, cfg, props, inp.llm_model, inp.llm_cache_path, inp.llm_min_value],
                task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=30), retry_policy=RetryPolicy(maximum_attempts=2))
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
                    handle = None  # give up on the batch: cached verdicts still apply, the rest stays '(unjudged)'
                    break
                await workflow.sleep(timedelta(minutes=inp.batch_poll_minutes))
        return await workflow.execute_activity(
            collect_judge_batch_activity,
            args=[inp.vault_path, cfg, props, handle, inp.llm_min_value, inp.llm_cache_path, inp.llm_model],
            task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=10), retry_policy=RetryPolicy(maximum_attempts=3))

    async def _propagate(self, inp: "ReorgInput") -> list["Proposal"]:
        if not inp.state_path:
            raise ApplicationError("propagate mode needs state_path", non_retryable=True)
        cfg = inp.config or DriftConfig()
        changed = await workflow.execute_activity(
            detect_changes_activity, args=[inp.vault_path, cfg, inp.state_path, inp.propagate_include_existing, inp.propagate_quiet_minutes, inp.propagate_max_notes],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10))
        if not changed:
            return []
        if inp.search_backend == "sqlite":
            await workflow.execute_activity(
                index_vault_activity, args=[inp.vault_path, cfg, inp.sqlite_path, inp.ollama_url, inp.embed_model],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(hours=1), retry_policy=RetryPolicy(maximum_attempts=3))
        plan = await workflow.execute_activity(
            plan_propagation_activity,
            args=[inp.vault_path, cfg, changed, inp.search_backend, inp.sqlite_path, inp.ollama_url, inp.embed_model,
                  inp.min_score, inp.llm_model, workflow.now().strftime("%Y-%m-%d")],
            task_queue=LLM_QUEUE, start_to_close_timeout=timedelta(minutes=30), retry_policy=RetryPolicy(maximum_attempts=2))
        await workflow.execute_activity(  # proposals are now durable in this workflow: don't re-propose these changes
            mark_seen_activity, args=[inp.state_path, plan.processed],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=5))
        return plan.proposals

    @workflow.run
    async def run(self, inp: ReorgInput) -> list["Proposal"]:
        if inp.mode == "links":
            if inp.search_backend == "sqlite":
                await workflow.execute_activity(
                    index_vault_activity, args=[inp.vault_path, inp.config or DriftConfig(), inp.sqlite_path,
                                                inp.ollama_url, inp.embed_model],
                    task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(hours=1), retry_policy=RetryPolicy(maximum_attempts=3))
            props = await workflow.execute_activity(
                plan_links_activity, args=[inp.vault_path, inp.config or DriftConfig(),
                                           inp.min_score, inp.max_links_per_note,
                                           inp.search_backend, inp.sqlite_path, inp.ollama_url, inp.embed_model],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=30))
            if inp.llm_model and props:
                props = await self._judge(inp, props)
        elif inp.mode == "propagate":
            props = await self._propagate(inp)
        elif inp.mode == "frontmatter":
            props = await workflow.execute_activity(
                plan_frontmatter_activity, args=[inp.vault_path, inp.config or DriftConfig()],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10))
        else:
            if inp.search_backend == "sqlite" and inp.sqlite_path and workflow.patched("reorg-index-v1"):
                try:
                    await workflow.execute_activity(  # a brand-new note has no vectors until it is indexed
                        index_vault_activity, args=[inp.vault_path, inp.config or DriftConfig(), inp.sqlite_path,
                                                    inp.ollama_url, inp.embed_model],
                        task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(hours=1), retry_policy=RetryPolicy(maximum_attempts=3))
                except ActivityError as e:  # a locked or broken index must not stop reorg: plan with the index as it is
                    workflow.logger.warning("reorg: re-index failed, planning with the existing index: %s", e)
            reorg_args = [inp.vault_path, inp.rules_note, inp.config or DriftConfig()]
            if inp.sqlite_path and workflow.patched("reorg-neighbors-v1"):  # patched(): in-flight runs replay without the index argument
                reorg_args.append(inp.sqlite_path)
            props = await workflow.execute_activity(
                plan_reorg_activity, args=reorg_args,
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10))
        if inp.state_path and props and workflow.patched("filter-rejected-v1"):  # patched(): workflows already in flight replay without this step
            props = await workflow.execute_activity(
                filter_rejected_activity, args=[inp.state_path, props],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2))
        auto = [p.id for p in props if p.action in inp.auto_approve and p.action in AUTO_SAFE]
        for p in props:
            if p.id in auto:
                p.status = "approved"
        self._props = {p.id: p for p in props}
        waiting = [p for p in props if p.status == "pending"]
        if inp.slack_channel and waiting and workflow.patched("slack-notify-v1"):
            await workflow.execute_activity(
                notify_proposals_activity, args=[inp.config or DriftConfig(), inp.slack_channel, workflow.info().workflow_id, waiting],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2))
            notified = True
        else:
            notified = False
        if notified and workflow.patched("slack-hidden-v1"):
            # Proposals touching never-send folders can't be shown in Slack, so once the post is out they are rejected
            # (remembered, never re-proposed) instead of leaving the visible ones waiting for a CLI decision.
            for p in self._props.values():
                if p.status == "pending" and is_hidden(p, inp.config or DriftConfig()):
                    p.status = "rejected"
        try:
            await workflow.wait_condition(
                lambda: not any(p.status == "pending" for p in self._props.values()),
                timeout=timedelta(days=inp.approval_timeout_days))
        except TimeoutError:
            for p in self._props.values():
                if p.status == "pending":
                    p.status = "expired"
        approved = [p for p in self._props.values() if p.status == "approved"]
        if inp.state_path and workflow.patched("record-decisions-v1"):
            await workflow.execute_activity(
                record_decisions_activity, args=[inp.state_path, list(self._props.values()), auto],
                task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2))
        if inp.git_dir and approved:
            applied = await workflow.execute_child_workflow(
                ApplyBatchesWorkflow.run, ApplyInput(inp.vault_path, inp.git_dir, approved, inp.batch_size, sync_check=inp.sync_check),
                id=f"{workflow.info().workflow_id}-apply")
            if inp.slack_channel and workflow.patched("slack-result-v1"):
                await workflow.execute_activity(
                    notify_result_activity, args=[inp.slack_channel, workflow.info().workflow_id, applied.results, applied.halted],
                    task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=2))
        return approved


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
    """snapshot -> apply batch -> snapshot -> wait for iCloud to settle -> next batch.
    Halts (never pushes on) if a new conflict copy appears or iCloud never settles."""

    def __init__(self) -> None:
        self.done: dict[str, str] = {}

    @workflow.query
    def progress(self) -> dict[str, str]:
        return self.done

    @workflow.run
    async def run(self, inp: ApplyInput) -> ApplyResult:
        opts = dict(task_queue=WRITE_QUEUE, start_to_close_timeout=timedelta(minutes=5))
        ps = [p for p in inp.proposals if p.status == "approved"]
        for i in range(0, len(ps), inp.batch_size):
            batch = ps[i:i + inp.batch_size]
            n = i // inp.batch_size + 1
            baseline = await workflow.execute_activity(conflicts_activity, inp.vault_path, **opts)
            await workflow.execute_activity(snapshot_activity, args=[inp.git_dir, inp.vault_path, f"before batch {n}"], **opts)
            res = await workflow.execute_activity(
                apply_batch_activity, args=[inp.vault_path, batch],
                heartbeat_timeout=timedelta(minutes=1), retry_policy=RetryPolicy(maximum_attempts=5), **opts)
            self.done.update(res)
            await workflow.execute_activity(snapshot_activity, args=[inp.git_dir, inp.vault_path, f"after batch {n}"], **opts)
            if not inp.sync_check:  # local-only vault: no sync to wait for, but still catch a conflict copy right away
                state, *detail = await workflow.execute_activity(settle_activity, args=[inp.vault_path, baseline, 0], **opts)
                if state == "conflict":
                    return ApplyResult(self.done, f"conflict copies after batch {n}: {detail}")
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
                return ApplyResult(self.done, f"iCloud did not settle after batch {n}")
        return ApplyResult(self.done)
