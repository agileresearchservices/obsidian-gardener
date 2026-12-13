"""Workflow code must still replay histories recorded by earlier versions: a run can be in flight across an upgrade.
A failure here means a change needs `workflow.patched`. apply.json predates apply_snapshotted_batch_activity; plan.json is one
planning run with its apply; import.json is one import."""
from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from gardener.import_flow import ImportWorkflow
from gardener.workflows import ApplyBatchesWorkflow, ReorgPlanWorkflow

HISTORIES = Path(__file__).parent / "histories"


@pytest.mark.parametrize("name,wid", [("apply", "rec-approve-apply"), ("plan", "rec-plan-apply"), ("import", "import-test")])
async def test_history_replays(name, wid):
    history = WorkflowHistory.from_json(wid, (HISTORIES / f"{name}.json").read_text())
    await Replayer(workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow, ImportWorkflow]).replay_workflow(history)
