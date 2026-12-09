from __future__ import annotations
from dataclasses import dataclass
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from .activities import plan_reorg_activity, run_drift_scan, write_report
    from .models import DriftConfig, Proposal

SLOW_QUEUE = "gardener-slow"


@dataclass
class DriftInput:
    vault_path: str
    report_dir: str
    config: DriftConfig | None = None


@workflow.defn
class DriftDetectorWorkflow:
    """Read-only. Scans the vault, writes a report outside it, returns the report path."""

    @workflow.run
    async def run(self, inp: DriftInput) -> str:
        report = await workflow.execute_activity(
            run_drift_scan,
            args=[inp.vault_path, inp.config or DriftConfig()],
            task_queue=SLOW_QUEUE,
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        stamp = workflow.now().strftime("%Y%m%d-%H%M%S")
        return await workflow.execute_activity(
            write_report,
            args=[report, inp.report_dir, stamp],
            task_queue=SLOW_QUEUE,
            start_to_close_timeout=timedelta(minutes=1),
        )


@dataclass
class ReorgInput:
    vault_path: str
    rules_note: str = "Folder Rules.md"
    config: DriftConfig | None = None
    approval_timeout_days: int = 14


@dataclass
class Decision:
    ids: list[str]
    approve: bool


@workflow.defn
class ReorgPlanWorkflow:
    """Plans moves, then waits (durably, days if needed) for `decide` signals.
    Approvals can arrive in chunks. Returns approved proposals; applying is step 5."""

    def __init__(self) -> None:
        self._props: dict[str, "Proposal"] = {}

    @workflow.signal
    def decide(self, d: Decision) -> None:
        for i in d.ids:
            p = self._props.get(i)
            if p and p.status == "pending":
                p.status = "approved" if d.approve else "rejected"

    @workflow.query
    def pending(self) -> list["Proposal"]:
        return [p for p in self._props.values() if p.status == "pending"]

    @workflow.run
    async def run(self, inp: ReorgInput) -> list["Proposal"]:
        props = await workflow.execute_activity(
            plan_reorg_activity, args=[inp.vault_path, inp.rules_note, inp.config or DriftConfig()],
            task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=10))
        self._props = {p.id: p for p in props}
        try:
            await workflow.wait_condition(
                lambda: not any(p.status == "pending" for p in self._props.values()),
                timeout=timedelta(days=inp.approval_timeout_days))
        except TimeoutError:
            for p in self._props.values():
                if p.status == "pending":
                    p.status = "expired"
        return [p for p in self._props.values() if p.status == "approved"]
