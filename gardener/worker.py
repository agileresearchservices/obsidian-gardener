"""Run: GARDENER_ROLE=control|slow|llm python -m gardener.worker   (TEMPORAL_ADDRESS default localhost:7233)
control = the single writer laptop (workflows + write activities); slow = read-only helpers."""
import asyncio, os
from temporalio.client import Client
from temporalio.worker import Worker
from . import activities as a, attributes
from .paths import secure_home
from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ApprovalWorkflow, ReorgPlanWorkflow, ReviewRejectionsWorkflow, WeeklySummaryWorkflow

READ = [a.resolve_input_activity, a.plan_reorg_activity, a.plan_links_activity, a.index_vault_activity, a.plan_frontmatter_activity, a.plan_tags_activity, a.auto_reject_activity, a.log_would_auto_activity, a.calibrated_floors_activity, a.weekly_summary_activity, a.detect_changes_activity, a.mark_seen_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity, a.clear_pending_activity, a.record_decisions_activity, a.notify_proposals_activity, a.notify_result_activity, a.notify_warning_activity]
LLM = [a.review_rejections_activity, a.plan_propagation_activity, a.submit_judge_batch_activity, a.judge_batch_status_activity, a.cancel_judge_batch_activity, a.collect_judge_batch_activity]
WRITE = [a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, a.settle_activity]


async def main() -> None:
    secure_home(create=True)
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    role = os.getenv("GARDENER_ROLE", "control")
    if role == "control":                                   # before polling: a workflow that upserts an unregistered attribute fails
        added = await attributes.ensure(client)
        if added:
            print(f"registered search attributes: {', '.join(added)}")
    wfs = [ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow, WeeklySummaryWorkflow, ReviewRejectionsWorkflow]
    workers = [Worker(client, task_queue=SLOW_QUEUE, workflows=wfs if role == "control" else [], activities=READ)]
    if role == "control":
        workers.append(Worker(client, task_queue=WRITE_QUEUE, activities=WRITE))
    if role in ("control", "llm"):  # whichever machine holds the Anthropic credentials
        workers.append(Worker(client, task_queue=LLM_QUEUE, activities=LLM))
    await asyncio.gather(*(w.run() for w in workers))


if __name__ == "__main__":
    asyncio.run(main())
