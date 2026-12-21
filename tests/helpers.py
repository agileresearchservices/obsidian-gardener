"""Shared test helpers: a time-skipping Temporal server with Gardener's workers, running one job at a time."""
import contextlib, uuid

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker


async def env_or_skip():
    try:
        return await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))


@contextlib.asynccontextmanager
async def gardening(*stubs):
    """Yields `run(inp)`: one planning run, applying included, returning its proposals with their `status`.
    Every real activity is registered; a stub replaces the one of the same activity name."""
    from gardener import worker as gw
    from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ReorgPlanWorkflow
    from gardener.chat_flow import ChatWorkflow
    name = lambda f: f.__temporal_activity_definition.name
    over = {name(f): f for f in stubs}
    pick = lambda fns: [over.get(name(f), f) for f in fns]
    env = await env_or_skip()
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow, ChatWorkflow], activities=pick(gw.READ)), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=pick(gw.WRITE)), \
                   Worker(env.client, task_queue=LLM_QUEUE, activities=pick(gw.LLM)):
            async def run(inp, wid: str | None = None):
                return await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=wid or str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            run.env = env
            yield run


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


requires_vec = pytest.mark.skipif(not _vec_loadable(), reason="this Python's sqlite3 cannot load extensions; sqlite-vec is unavailable")
