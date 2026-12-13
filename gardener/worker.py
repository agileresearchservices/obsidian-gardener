"""Run: GARDENER_ROLE=control|slow|llm python -m gardener.worker   (TEMPORAL_ADDRESS default localhost:7233)
control = the single writer laptop (workflows + write activities); slow = read-only helpers."""
import asyncio, logging, os
from temporalio.client import Client
from temporalio.worker import Worker
from . import activities as a, attributes, import_activities as ia, plugins
from .import_flow import ImportWorkflow
from .paths import secure_home
from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ReorgPlanWorkflow

READ = [a.resolve_input_activity, a.plan_reorg_activity, a.plan_links_activity, a.index_vault_activity, a.plan_frontmatter_activity,
        a.plan_tags_activity, a.detect_changes_activity, a.mark_seen_activity, a.filter_rejected_activity, a.record_skipped_activity,
        a.log_would_apply_activity, a.record_applied_activity, a.record_event_activity, a.log_run_activity]
LLM = [a.plan_propagation_activity, a.submit_judge_batch_activity, a.judge_batch_status_activity, a.cancel_judge_batch_activity, a.collect_judge_batch_activity]
WRITE = [a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, a.settle_activity]


def log_to_console() -> None:
    """Show Gardener's own messages, one line per run among them, with the time. Services send this to logs/worker.log."""
    log = logging.getLogger("gardener")
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)


async def main() -> None:
    log_to_console()
    secure_home(create=True)
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    role = os.getenv("GARDENER_ROLE", "control")
    if role == "control":                                   # before polling: a workflow that upserts an unregistered attribute fails
        added = await attributes.ensure(client)
        if added:
            print(f"registered search attributes: {', '.join(added)}")
    extra = plugins.load()
    # ImportWorkflow is always registered and idle until a plugin is turned on, so turning one on needs no restart
    wfs = [ReorgPlanWorkflow, ApplyBatchesWorkflow, ImportWorkflow, *(w for x in extra for w in x.workflows)]
    read = [*READ, *ia.ACTIVITIES_READ, *(f for x in extra for f in x.read_activities)]
    llm = [*LLM, *ia.ACTIVITIES_LLM, *(f for x in extra for f in x.llm_activities)]
    workers = [Worker(client, task_queue=SLOW_QUEUE, workflows=wfs if role == "control" else [], activities=read)]
    if role == "control":
        workers.append(Worker(client, task_queue=WRITE_QUEUE, activities=WRITE))
    if role in ("control", "llm"):  # whichever machine holds the Anthropic credentials
        workers.append(Worker(client, task_queue=LLM_QUEUE, activities=llm))
    await asyncio.gather(*(w.run() for w in workers))


if __name__ == "__main__":
    asyncio.run(main())
