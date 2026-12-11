"""Re-run a planning run from just before it searched, keeping what it had already done (Temporal Workflow Reset).

    python -m gardener.approve reset <planning-workflow-id> [--dry-run]

Useful after you fixed a note or the taxonomy and want that same run replayed from its first planning step. Refused while the
run is still open or while its `<id>-approve` workflow is still running (a reset would start a second approval with the same id).
For most cases `python -m gardener.run <mode>` is simpler: planners are cheap."""
from __future__ import annotations
import subprocess
from temporalio.api.enums.v1 import EventType

PLAN_PREFIXES = ("plan_", "index_vault", "detect_changes")


def reset_point(events) -> int | None:
    """Event id of the workflow task that completed just before the first planning/indexing activity was scheduled."""
    for e in events:
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
            attrs = e.activity_task_scheduled_event_attributes
            if attrs.activity_type.name.startswith(PLAN_PREFIXES):
                return attrs.workflow_task_completed_event_id or None
    return None


async def reset(client, wf_id: str, dry_run: bool = False, address: str = "localhost:7233") -> str:
    handle = client.get_workflow_handle(wf_id)
    desc = await handle.describe()
    if desc.status is None or desc.status.name == "RUNNING":
        return f"{wf_id} is still running; wait for it to finish"
    try:
        child = await client.get_workflow_handle(f"{wf_id}-approve").describe()
        if child.status is not None and child.status.name == "RUNNING":
            return f"{wf_id}-approve is still waiting for decisions; resetting would start a second approval. Decide or cancel it first."
    except Exception:  # noqa: BLE001 - no approval workflow: nothing to collide with
        pass
    history = await handle.fetch_history()
    event_id = reset_point(history.events)
    if event_id is None:
        return "no planning step found in that run's history"
    if dry_run:
        return f"would reset {wf_id} to event {event_id} (just before its first planning step)"
    r = subprocess.run(["temporal", "workflow", "reset", "--address", address, "--workflow-id", wf_id, "--event-id", str(event_id),
                        "--reason", "gardener: re-plan from the first planning step"], capture_output=True, text=True)
    return (r.stdout or r.stderr).strip() or f"reset {wf_id} to event {event_id}"
