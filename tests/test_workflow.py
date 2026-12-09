import uuid
from pathlib import Path
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener.activities import run_drift_scan, write_report
from gardener.workflows import SLOW_QUEUE, DriftDetectorWorkflow, DriftInput


async def test_drift_workflow(tmp_path):
    vault = tmp_path / "v"; vault.mkdir()
    (vault / "x.md").write_text("hello")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:  # test server binary needs a download
        pytest.skip(f"no Temporal test server: {e}")
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[DriftDetectorWorkflow],
                          activities=[run_drift_scan, write_report]):
            out = await env.client.execute_workflow(
                DriftDetectorWorkflow.run, DriftInput(str(vault), str(tmp_path / "r")),
                id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    text = Path(out).read_text()
    assert "1 notes scanned" in text and "orphan" in text
    assert not list(vault.glob("drift-*")), "must not write into the vault"
