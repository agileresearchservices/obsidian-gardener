"""Workflow code must still replay histories recorded by earlier versions: a run can be in flight across an upgrade.
A failure here means a change needs `workflow.patched`. plan.json is one
planning run with its apply; import.json is one import; chat.json is one conversation (a message, a staged change, its approval)."""
from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from gardener.chat_flow import ChatWorkflow
from gardener.import_flow import ImportWorkflow
from gardener.workflows import ApplyBatchesWorkflow, ReorgPlanWorkflow

HISTORIES = Path(__file__).parent / "histories"


@pytest.mark.parametrize("name,wid", [("plan", "rec-plan-apply"), ("import", "import-test"), ("chat", "chat-8a266fe6-6d14-47fe-9255-33b64ad88d48")])
async def test_history_replays(name, wid):
    history = WorkflowHistory.from_json(wid, (HISTORIES / f"{name}.json").read_text())
    await Replayer(workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow, ImportWorkflow, ChatWorkflow]).replay_workflow(history)
