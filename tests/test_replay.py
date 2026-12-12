"""Workflow code must still replay histories recorded by earlier versions: approvals stay open for days across upgrades.
The fixtures were recorded with the code before apply_snapshotted_batch_activity; a failure here means a change needs
`workflow.patched`."""
from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from gardener.workflows import ApplyBatchesWorkflow, ApprovalWorkflow

HISTORIES = sorted((Path(__file__).parent / "histories").glob("*.json"))


@pytest.mark.parametrize("path", HISTORIES, ids=lambda p: p.stem)
async def test_history_replays(path):
    wf_id = "rec-approve-apply" if path.stem.startswith("apply") else "rec-approve"
    await Replayer(workflows=[ApprovalWorkflow, ApplyBatchesWorkflow]).replay_workflow(WorkflowHistory.from_json(wf_id, path.read_text()))


def test_there_are_histories():
    assert len(HISTORIES) >= 4
