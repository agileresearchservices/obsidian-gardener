"""What spans all open approval workflows: the one Slack digest and its bulk buttons read every pending proposal, not one
workflow's. Workflows are addressed by type and by query/signal *name* so this module imports nothing from workflows.py
(activities import it, and workflows import activities)."""
from __future__ import annotations
from .models import Proposal

APPROVAL_QUERY = 'WorkflowType="ApprovalWorkflow" AND ExecutionStatus="Running"'


async def pending_by_wf(client, skip: str = "") -> dict[str, list[Proposal]]:
    """{workflow id: proposals still waiting for a decision} for every running approval workflow except `skip`. A workflow
    that cannot be queried (finishing, replaying) is left out rather than failing the caller."""
    out: dict[str, list[Proposal]] = {}
    async for wf in client.list_workflows(APPROVAL_QUERY):
        if wf.id == skip:
            continue
        handle = client.get_workflow_handle(wf.id)
        try:  # "visible": the owning workflow already dropped what its own config hides; older workflows only have "pending"
            pending = await handle.query("visible", result_type=list[Proposal])
        except Exception:  # noqa: BLE001
            try:
                pending = await handle.query("pending", result_type=list[Proposal])
            except Exception:  # noqa: BLE001
                continue
        if pending:
            out[wf.id] = pending
    return out
