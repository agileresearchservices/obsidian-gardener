"""Uninstall and setup against a real, throwaway Temporal dev server (never one that is already running)."""
import asyncio, shutil, uuid
from datetime import timedelta

import pytest
from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec, ScheduleState

from gardener import schedule, wizard

needs_temporal = pytest.mark.skipif(not shutil.which("temporal"), reason="needs the Temporal CLI")


@pytest.fixture
async def server():
    from temporalio.testing import WorkflowEnvironment
    env = await WorkflowEnvironment.start_local(dev_server_existing_path=shutil.which("temporal"))
    try:
        yield env.client
    finally:
        await env.shutdown()


def bystander() -> Schedule:
    return Schedule(action=ScheduleActionStartWorkflow("SomeoneElsesWorkflow", id="theirs-run", task_queue="theirs"),
                    spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(hours=1))]), state=ScheduleState(paused=False))


async def running(client) -> set[str]:
    return {wf.id async for wf in client.list_workflows('ExecutionStatus="Running"')}


async def until(check, seconds: float = 15) -> None:
    """Listing schedules and workflows is eventually consistent: wait for it to catch up."""
    for _ in range(int(seconds * 5)):
        if await check():
            return
        await asyncio.sleep(0.2)
    raise AssertionError("the server did not get there")


@needs_temporal
async def test_uninstall_removes_only_gardeners_schedules_and_workflows(server, tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "claude_works", lambda: False)
    monkeypatch.setattr(schedule, "_client", lambda: _same(server))
    await schedule.install(str(tmp_path), str(tmp_path))
    await server.create_schedule("theirs", bystander())
    mine, theirs = f"gardener-tags-{uuid.uuid4().hex[:6]}", "theirs-1"
    for wid in (mine, theirs):          # no worker polls these queues, so both stay running
        await server.start_workflow("SomeWorkflow", id=wid, task_queue="nobody-polls-this")
    await until(lambda: _has(server, {*schedule.PLANS, schedule.BRIEFING, "theirs"}, {mine, theirs}))

    names, stopped = await wizard.drop_temporal(server)

    assert set(names) == {*schedule.PLANS, schedule.BRIEFING} and stopped == 1
    await until(lambda: _has(server, {"theirs"}, {theirs}, exactly=True))


async def _has(client, schedules: set[str], workflows: set[str], exactly: bool = False) -> bool:
    now = {s.id async for s in await client.list_schedules()}, await running(client)
    return now == (schedules, workflows) if exactly else schedules <= now[0] and workflows <= now[1]


@needs_temporal
async def test_installing_the_schedules_again_keeps_what_was_paused(server, tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "claude_works", lambda: False)
    monkeypatch.setattr(schedule, "_client", lambda: _same(server))
    await schedule.install(str(tmp_path), str(tmp_path))
    await schedule.set_paused(["gardener-tags"], True)
    await schedule.set_paused(["gardener-reorg"], False)
    before = await schedule.schedule_states(server)
    await schedule.install(str(tmp_path), str(tmp_path))
    assert await schedule.schedule_states(server) == before and before["gardener-tags"] and not before["gardener-reorg"]


async def _same(client):
    return client
