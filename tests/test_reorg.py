import uuid
from datetime import timedelta
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener.activities import plan_reorg_activity, run_drift_scan, write_report
from gardener.models import DriftConfig
from gardener.planner import parse_rules
from gardener.workflows import SLOW_QUEUE, Decision, DriftDetectorWorkflow, ReorgInput, ReorgPlanWorkflow

RULES = "# Rules\n\n## Folders\n- projects\n- people\n\n## Other\n- ignored\n"


def vault(tmp):
    (tmp / "projects").mkdir(); (tmp / "inbox").mkdir(); (tmp / "people").mkdir()
    (tmp / "Folder Rules.md").write_text(RULES)
    (tmp / "projects/a.md").write_text("x")
    (tmp / "projects/b.md").write_text("y")
    (tmp / "inbox/n1.md").write_text("[[a]] [[b]]")
    (tmp / "inbox/n2.md").write_text("[[a]]")
    (tmp / "inbox/n3.md").write_text("no hints")
    (tmp / "inbox/n4.md").write_text("#people/bob")
    return tmp


def test_parse_rules():
    assert parse_rules(RULES) == ["projects", "people"]


async def run_wf(tmp, drive):
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[DriftDetectorWorkflow, ReorgPlanWorkflow],
                          activities=[run_drift_scan, write_report, plan_reorg_activity]):
            h = await env.client.start_workflow(ReorgPlanWorkflow.run, ReorgInput(str(tmp), approval_timeout_days=3, search_backend="local"),
                                                id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            return await drive(env, h)


async def wait_pending(h):
    import asyncio
    for _ in range(50):
        try:
            p = await h.query(ReorgPlanWorkflow.pending)
            if p:
                return p
        except Exception:
            pass
        await asyncio.sleep(0.1)
    raise AssertionError("no pending")


async def test_partial_approval_then_expiry(tmp_path):
    async def drive(env, h):
        p = await wait_pending(h)
        assert {x.id for x in p} == {"move:inbox/n1.md", "move:inbox/n2.md", "move:inbox/n4.md"}
        await h.signal(ReorgPlanWorkflow.decide, Decision(["move:inbox/n1.md"], True))
        await h.signal(ReorgPlanWorkflow.decide, Decision(["move:inbox/n2.md"], False))
        return await h.result()  # n4 never decided -> expires after 3 days (time skipped)
    res = await run_wf(vault(tmp_path), drive)
    assert [(p.id, p.payload["to"]) for p in res] == [("move:inbox/n1.md", "projects/n1.md")]
    assert (tmp_path / "inbox/n1.md").exists(), "plan must not touch the vault"


async def test_all_approved_finishes_early(tmp_path):
    async def drive(env, h):
        p = await wait_pending(h)
        await h.signal(ReorgPlanWorkflow.decide, Decision([x.id for x in p], True))
        return await h.result()
    res = await run_wf(vault(tmp_path), drive)
    assert len(res) == 3


async def test_failed_reindex_does_not_stop_reorg(tmp_path):
    from temporalio import activity
    from temporalio.exceptions import ApplicationError

    ran: list = []

    @activity.defn(name="index_vault_activity")
    async def broken_index(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> int:
        ran.append(1)
        raise ApplicationError("database is locked", non_retryable=True)

    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[DriftDetectorWorkflow, ReorgPlanWorkflow],
                          activities=[run_drift_scan, write_report, plan_reorg_activity, broken_index]):
            inp = ReorgInput(str(v), approval_timeout_days=3, search_backend="sqlite", sqlite_path=str(tmp_path / "idx.db"))
            h = await env.client.start_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            p = await wait_pending(h)
            assert {x.id for x in p} == {"move:inbox/n1.md", "move:inbox/n2.md", "move:inbox/n4.md"}
            await h.signal(ReorgPlanWorkflow.decide, Decision([x.id for x in p], True))
            assert len(await h.result()) == 3
    assert ran  # the index activity really ran and failed


async def test_failed_reindex_does_not_stop_links_either(tmp_path):
    from temporalio import activity
    from temporalio.exceptions import ApplicationError
    calls = []

    @activity.defn(name="index_vault_activity")
    async def broken_index(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> int:
        calls.append(1)
        raise ApplicationError("database is locked", non_retryable=True)

    from gardener.activities import plan_links_activity
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[DriftDetectorWorkflow, ReorgPlanWorkflow],
                          activities=[run_drift_scan, write_report, plan_links_activity, broken_index]):
            inp = ReorgInput(str(v), mode="links", approval_timeout_days=1, search_backend="sqlite", sqlite_path=str(tmp_path / "idx.db"))
            await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    assert calls  # the index step ran, failed, and the run still completed
