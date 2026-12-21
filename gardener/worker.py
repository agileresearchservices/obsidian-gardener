"""Run: GARDENER_ROLE=control|slow|llm python -m gardener.worker   (TEMPORAL_ADDRESS default localhost:7234)
control = the single writer laptop (workflows + write activities); slow = read-only helpers."""
import asyncio, logging, os
from temporalio.client import Client
from temporalio.worker import Worker
from . import activities as a, chat_activities as ca, import_activities as ia
from .briefing import BriefingWorkflow, briefing_activity
from .chat_flow import ChatWorkflow
from .reminder_flow import ReminderWorkflow, reminder_fire_activity
from .import_flow import ImportWorkflow
from .paths import secure_home, temporal_address
from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ReorgPlanWorkflow

READ = [a.resolve_input_activity, a.plan_reorg_activity, a.plan_links_activity, a.index_vault_activity, a.reindex_paths_activity, a.plan_frontmatter_activity,
        a.plan_tags_activity, a.detect_changes_activity, a.mark_seen_activity, a.filter_rejected_activity, a.record_skipped_activity,
        a.log_would_apply_activity, a.record_applied_activity, a.record_event_activity, a.log_run_activity,
        ca.chat_user_message_activity, ca.chat_note_activity, ca.chat_tools_activity, reminder_fire_activity, briefing_activity]
LLM = [ca.chat_step_activity, a.plan_propagation_activity, a.submit_judge_batch_activity, a.judge_batch_status_activity, a.cancel_judge_batch_activity, a.collect_judge_batch_activity]
WRITE = [a.conflicts_activity, a.apply_snapshotted_batch_activity, a.apply_user_changes_activity, a.settle_activity]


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
    client = await Client.connect(temporal_address())
    role = os.getenv("GARDENER_ROLE", "control")
    # ImportWorkflow is always registered and idle until a plugin is turned on, so turning one on needs no restart
    wfs = [ReorgPlanWorkflow, ApplyBatchesWorkflow, ImportWorkflow, ChatWorkflow, ReminderWorkflow, BriefingWorkflow]
    read, llm = [*READ, *ia.ACTIVITIES_READ], [*LLM, *ia.ACTIVITIES_LLM]
    workers = [Worker(client, task_queue=SLOW_QUEUE, workflows=wfs if role == "control" else [], activities=read)]
    if role == "control":
        workers.append(Worker(client, task_queue=WRITE_QUEUE, activities=WRITE))
    if role in ("control", "llm"):  # whichever machine holds the Anthropic credentials
        workers.append(Worker(client, task_queue=LLM_QUEUE, activities=llm))
    await asyncio.gather(*(w.run() for w in workers))


if __name__ == "__main__":
    asyncio.run(main())
