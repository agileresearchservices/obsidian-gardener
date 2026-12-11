"""Shared test helpers: planning now ends by starting an `<id>-approve` workflow; tests talk to that handle."""
import asyncio, uuid
from temporalio.client import WorkflowHandle


class _SkippingHandle(WorkflowHandle):
    """A handle from get_workflow_handle doesn't unlock time skipping on result() (only start_workflow's does), so a test
    waiting on an approval that ends by timeout would hang. Same fix the SDK applies to started handles."""
    env = None

    async def result(self, **kw):
        if self.env is not None and hasattr(self.env, "time_skipping_unlocked"):
            async with self.env.time_skipping_unlocked():
                return await super().result(**kw)
        return await super().result(**kw)


async def approval(env, plan_id: str, timeout: float = 30):
    """Handle of the ApprovalWorkflow a planning run started (polls until it exists)."""
    from gardener.models import Proposal
    h = env.client.get_workflow_handle(plan_id + "-approve", result_type=list[Proposal])
    h.__class__, h.env = _SkippingHandle, env
    for _ in range(int(timeout / 0.05)):
        try:
            await h.describe()
            return h
        except Exception:
            await asyncio.sleep(0.05)
    raise AssertionError(f"no approval workflow started for {plan_id}")


async def start_plan(env, inp, plan_id: str | None = None):
    """Start a planning run and return the handle of the approval workflow it hands its proposals to, so a test can query,
    signal and wait on it exactly as it did when planning and approval were one workflow."""
    from gardener.workflows import SLOW_QUEUE, ReorgPlanWorkflow
    plan = await env.client.start_workflow(ReorgPlanWorkflow.run, inp, id=plan_id or str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    return await approval(env, plan.id)


def _vec_loadable() -> bool:
    """False on a Python whose sqlite3 cannot load extensions (e.g. python.org/setup-python builds on macOS): Gardener then runs keyword-only."""
    try:
        import sqlite3, sqlite_vec
        db = sqlite3.connect(":memory:")
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        return True
    except Exception:  # noqa: BLE001
        return False


import pytest
requires_vec = pytest.mark.skipif(not _vec_loadable(), reason="this Python's sqlite3 cannot load extensions; sqlite-vec is unavailable")
