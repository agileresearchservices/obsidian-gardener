"""Run: python -m gardener.worker  (TEMPORAL_ADDRESS defaults to localhost:7233)."""
import asyncio, os
from temporalio.client import Client
from temporalio.worker import Worker
from .activities import plan_reorg_activity, run_drift_scan, write_report
from .workflows import SLOW_QUEUE, DriftDetectorWorkflow, ReorgPlanWorkflow


async def main() -> None:
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    worker = Worker(client, task_queue=SLOW_QUEUE, workflows=[DriftDetectorWorkflow, ReorgPlanWorkflow],
                    activities=[run_drift_scan, write_report, plan_reorg_activity])
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
