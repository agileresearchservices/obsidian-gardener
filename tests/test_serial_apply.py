"""Runs that finish together apply one batch at a time, and a failure is retried, recorded and reported sanely."""
import asyncio, subprocess, threading, time, uuid

import pytest

from temporalio import activity
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker

from gardener import activities as a
from gardener import undo
from gardener.decisions import DecisionStore
from gardener.models import DriftConfig, Proposal, ReorgInput
from gardener.snapshot import vault_lock
from gardener.workflows import SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ApplyInput
from tests.helpers import env_or_skip, gardening


def link(name):
    return Proposal(f"link:{name}->x", "add_link", name, "r", {"link": "x"}, status="approved")


def vault(t, n=6):
    v = t / "vault"; v.mkdir()
    for i in range(n):
        (v / f"n{i}.md").write_text(f"note {i}\n")
    return v, str(t / "snapshots.git")


def labels(g):
    return subprocess.run(["git", "--git-dir", g, "log", "--format=%s"], check=True, capture_output=True, text=True).stdout.split("\n")


async def test_two_applies_at_once_stay_separately_undoable(tmp_path):
    v, g = vault(tmp_path)
    env = await env_or_skip()
    acts = [a.conflicts_activity, a.apply_snapshotted_batch_activity]
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ApplyBatchesWorkflow]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=acts):
            await asyncio.gather(*(env.client.execute_workflow(
                ApplyBatchesWorkflow.run, ApplyInput(str(v), g, [link(f"n{i}.md") for i in ids], batch_size=1, sync_check=False),
                id=str(uuid.uuid4()), task_queue=SLOW_QUEUE) for ids in ((0, 1, 2), (3, 4, 5))))
    done = undo.batches(g, 20)
    assert len(done) == 6
    for sha, _, _ in done:
        assert len(undo.undo(str(v), g, sha)) == 1     # each batch pairs with its own "before": one file each


def test_a_long_step_keeps_heartbeating():
    env, beats = ActivityEnvironment(), []
    env.on_heartbeat = lambda *d: beats.append(1)

    @activity.defn
    @a.offload
    def slow() -> None:
        with a.heartbeating(every=0.05):
            time.sleep(0.4)          # one long git command: nothing in it heartbeats

    asyncio.run(env.run(slow))
    assert len(beats) >= 3


def test_the_lock_makes_a_second_writer_wait(tmp_path):
    g, order = str(tmp_path / "s.git"), []

    def second():
        with vault_lock(g, lambda: order.append("waiting")):
            order.append("second")

    with vault_lock(g):
        t = threading.Thread(target=second); t.start()
        time.sleep(0.5)
        order.append("first done")
    t.join()
    assert order[0] == "waiting" and order[-2:] == ["first done", "second"]


def test_a_retried_apply_keeps_the_first_before_snapshot(tmp_path, monkeypatch):
    """The first attempt died after changing one note: undo must still cover that change."""
    v, g = vault(tmp_path, 2)
    env = ActivityEnvironment()
    real = a._apply_batch

    def dies_midway(vault_path, batch, private=None):
        real(vault_path, batch[:1])
        raise SystemExit("worker killed")

    real_snapshot = a.snapshot_or_zip
    monkeypatch.setattr(a, "_apply_batch", dies_midway)
    monkeypatch.setattr(a, "snapshot_or_zip", lambda gd, vp, label: "" if label.startswith("after") else real_snapshot(gd, vp, label))
    ps = [link("n0.md"), link("n1.md")]
    try:
        asyncio.run(env.run(a.apply_snapshotted_batch_activity, g, str(v), 1, ps))
    except BaseException:  # noqa: B036
        pass
    monkeypatch.undo()
    out = asyncio.run(env.run(a.apply_snapshotted_batch_activity, g, str(v), 1, ps))
    assert list(out.values()) == ["already_applied", "applied"]
    assert [l.split(" [")[0] for l in labels(g) if l] == ["after batch 1", "before batch 1"]
    assert undo.undo(str(v), g, undo.batches(g)[0][0]) == ["restore n0.md", "restore n1.md"]


def test_a_retried_record_counts_a_change_once(tmp_path):
    p = Proposal("tag:a.md#ai", "add_tag", "a.md", "r", {"tag": "ai"}, status="applied")
    store = DecisionStore(str(tmp_path / "state.db"))
    store.record([p], run="r1"); store.record([p], run="r1")
    assert store.stats()[0][1] == 1
    store.record([p], run="r2")
    assert store.stats()[0][1] == 2
    store.close()


async def test_a_failed_apply_fails_the_run_and_is_kept_for_status(tmp_path):
    from temporalio.client import WorkflowFailureError
    v = tmp_path / "v"; v.mkdir()
    (v / "secretname.md").write_text("body\n")

    @activity.defn(name="apply_snapshotted_batch_activity")
    async def broken(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal], state_path: str) -> dict[str, str]:
        raise OSError("disk gone")

    state = str(tmp_path / "state.db")
    async with gardening(broken) as run:
        with pytest.raises(WorkflowFailureError):
            await run(ReorgInput(str(v), mode="frontmatter", state_path=state, git_dir=str(tmp_path / "s.git"), sync_check=False,
                                 config=DriftConfig(frontmatter_defaults={"status": "current"})))
    store = DecisionStore(state)
    said = [text for _, text in store.events(0)]
    store.close()
    assert len(said) == 1 and "failed" in said[0] and "secretname" not in said[0]


async def test_an_abandoned_attempt_does_nothing_once_it_gets_the_lock(tmp_path):
    """Temporal gave up on this attempt while it was waiting: its thread cannot be killed, so it must check before acting."""
    v, g = vault(tmp_path, 1)
    env = ActivityEnvironment()
    with vault_lock(g):
        task = asyncio.create_task(env.run(a.apply_snapshotted_batch_activity, g, str(v), 1, [link("n0.md")]))
        await asyncio.sleep(0.5)
        env.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(1)                          # the orphaned thread now gets the lock
    assert (v / "n0.md").read_text() == "note 0\n" and not (tmp_path / "snapshots.git").exists()


def test_a_retry_of_finished_work_adds_nothing_to_undo(tmp_path):
    """The first attempt finished but its result was lost, and another run's batch went in before the retry."""
    v, g = vault(tmp_path, 2)
    env = ActivityEnvironment()

    def attempt(n, proposal):
        return list(asyncio.run(env.run(a.apply_snapshotted_batch_activity, g, str(v), n, [proposal])).values())

    assert attempt(1, link("n0.md")) == ["applied"]
    assert attempt(2, link("n1.md")) == ["applied"]                 # another batch in between
    assert attempt(1, link("n0.md")) == ["already_applied"]         # the retry
    assert [label.split(" [")[0] for _, _, label in undo.batches(g)] == ["after batch 2", "after batch 1"]
