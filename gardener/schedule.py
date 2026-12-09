"""Create the weekly drift schedule: python -m gardener.schedule <vault_path> <report_dir>"""
import asyncio, os, sys
from datetime import timedelta
from temporalio.client import Client, Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec
from .workflows import SLOW_QUEUE, DriftDetectorWorkflow, DriftInput


async def main(vault: str, reports: str) -> None:
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    await client.create_schedule(
        "gardener-drift-weekly",
        Schedule(
            action=ScheduleActionStartWorkflow(
                DriftDetectorWorkflow.run, DriftInput(vault, reports),
                id="gardener-drift", task_queue=SLOW_QUEUE),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=7))]),
        ),
    )


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
