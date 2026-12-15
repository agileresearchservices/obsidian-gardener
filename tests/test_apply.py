import subprocess, uuid
from pathlib import Path
from temporalio.worker import Worker
from gardener import activities as a
from gardener.applier import apply_move, rewrite_links
from gardener.models import Proposal
from gardener.settle import check_settled, find_conflicts
from gardener.snapshot import snapshot
from gardener.workflows import WRITE_QUEUE, ApplyBatchesWorkflow, ApplyInput
from tests.helpers import env_or_skip


def mv(src, dst):
    return Proposal(id=f"move:{src}", action="move", target=src, reason="r", payload={"to": dst}, status="approved")


def mkvault(t: Path):
    (t / "inbox").mkdir(); (t / "projects").mkdir()
    (t / "inbox/n1.md").write_text("x"); (t / "inbox/n2.md").write_text("y")
    (t / "projects/a.md").write_text("[[inbox/n1]] [[inbox/n1.md#h|alias]] [[n1]] [[n2]]")
    return t


def test_rewrite_links():
    s = "[[inbox/n1]] [[inbox/n1#h|x]] [[n1]] [[other/inbox/n1]]"
    assert rewrite_links(s, "inbox/n1.md", "projects/n1.md") == "[[projects/n1]] [[projects/n1#h|x]] [[n1]] [[other/inbox/n1]]"


def test_apply_move_idempotent_and_safe(tmp_path):
    v = mkvault(tmp_path)
    assert apply_move(str(v), mv("inbox/n1.md", "projects/n1.md")) == "applied"
    assert (v / "projects/n1.md").read_text() == "x" and not (v / "inbox/n1.md").exists()
    assert "[[projects/n1]]" in (v / "projects/a.md").read_text() and "[[n1]]" in (v / "projects/a.md").read_text()
    assert apply_move(str(v), mv("inbox/n1.md", "projects/n1.md")) == "already_applied"
    (v / "projects/n2.md").write_text("other")
    assert apply_move(str(v), mv("inbox/n2.md", "projects/n2.md")) == "skipped:destination_exists"
    assert (v / "inbox/n2.md").exists()
    (v / "people").mkdir(); (v / "people/n2.md").write_text("dup")
    (v / "projects/n2.md").unlink()
    assert apply_move(str(v), mv("inbox/n2.md", "projects/n2.md")) == "skipped:stem_collision"


def test_settle(tmp_path):
    (tmp_path / "a.md").write_text("x")
    import time
    now = time.time() + 100
    assert check_settled(str(tmp_path), [], 30, now)[0] == "settled"
    assert check_settled(str(tmp_path), [], 30, now - 99)[0] == "unsettled"
    (tmp_path / "a 2.md").write_text("conflict")
    assert find_conflicts(str(tmp_path)) == ["a 2.md"]
    assert check_settled(str(tmp_path), [], 30, now)[0] == "conflict"
    assert check_settled(str(tmp_path), ["a 2.md"], 30, now)[0] == "settled"
    (tmp_path / "b.md.icloud").write_text("")
    assert check_settled(str(tmp_path), ["a 2.md"], 30, now)[0] == "unsettled"


def test_snapshot(tmp_path):
    v = tmp_path / "vault"; v.mkdir(); (v / "a.md").write_text("1")
    g = str(tmp_path / "snap.git")
    s1 = snapshot(g, str(v), "one")
    (v / "a.md").write_text("2")
    s2 = snapshot(g, str(v), "two")
    assert s1 != s2 and snapshot(g, str(v), "three") != s2  # empty commits allowed
    assert subprocess.run(["git", "--git-dir", g, "show", f"{s1}:a.md"], capture_output=True, text=True).stdout == "1"
    assert not (v / ".git").exists()


def workers(env):
    return Worker(env.client, task_queue=WRITE_QUEUE, workflows=[ApplyBatchesWorkflow],
                  activities=[a.conflicts_activity, a.apply_snapshotted_batch_activity, a.settle_activity])


async def test_apply_workflow_batches(tmp_path):
    v = mkvault(tmp_path / "v") if (tmp_path / "v").mkdir() is None else None
    env = await env_or_skip()
    async with env:
        async with workers(env):
            res = await env.client.execute_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(str(v), str(tmp_path / "s.git"),
                           [mv("inbox/n1.md", "projects/n1.md"), mv("inbox/n2.md", "projects/n2.md")],
                           batch_size=1, quiet_seconds=0),
                id=str(uuid.uuid4()), task_queue=WRITE_QUEUE)
    assert res.halted == "" and set(res.results.values()) == {"applied"}
    log = subprocess.run(["git", "--git-dir", str(tmp_path / "s.git"), "log", "--format=%s"], capture_output=True, text=True).stdout.split("\n")
    assert [l.split(" [")[0] for l in log if l] == ["after batch 2", "before batch 2", "after batch 1", "before batch 1"]


async def test_apply_halts_on_conflict(tmp_path):
    from temporalio import activity
    (tmp_path / "v").mkdir(); v = mkvault(tmp_path / "v")

    @activity.defn(name="apply_snapshotted_batch_activity")
    async def apply_with_conflict(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal], state_path: str = "") -> dict[str, str]:
        out = {p.id: apply_move(vault_path, p) for p in batch}
        (Path(vault_path) / "projects/a 2.md").write_text("icloud conflict copy")  # iCloud misbehaves mid-batch
        return out

    env = await env_or_skip()
    async with env:
        w1 = Worker(env.client, task_queue=WRITE_QUEUE, workflows=[ApplyBatchesWorkflow],
                    activities=[a.conflicts_activity, apply_with_conflict, a.settle_activity])
        async with w1:
            res = await env.client.execute_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(str(v), str(tmp_path / "s.git"),
                           [mv("inbox/n1.md", "projects/n1.md"), mv("inbox/n2.md", "projects/n2.md")],
                           batch_size=1, quiet_seconds=0),
                id=str(uuid.uuid4()), task_queue=WRITE_QUEUE)
    assert res.halted.startswith("conflict copies after batch 1")
    assert (v / "inbox/n2.md").exists(), "batch 2 must not run after a conflict"


async def test_apply_halts_on_conflict_without_the_icloud_wait(tmp_path):
    from temporalio import activity
    (tmp_path / "v").mkdir(); v = mkvault(tmp_path / "v")

    @activity.defn(name="apply_snapshotted_batch_activity")
    async def apply_with_conflict(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal], state_path: str = "") -> dict[str, str]:
        out = {p.id: apply_move(vault_path, p) for p in batch}
        (Path(vault_path) / "projects/a 2.md").write_text("conflict copy")
        return out

    env = await env_or_skip()
    async with env:
        async with Worker(env.client, task_queue=WRITE_QUEUE, workflows=[ApplyBatchesWorkflow],
                          activities=[a.conflicts_activity, apply_with_conflict]):  # no settle activity registered
            res = await env.client.execute_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(str(v), str(tmp_path / "s.git"),
                           [mv("inbox/n1.md", "projects/n1.md"), mv("inbox/n2.md", "projects/n2.md")], batch_size=1, sync_check=False),
                id=str(uuid.uuid4()), task_queue=WRITE_QUEUE)
    assert res.halted.startswith("conflict copies after batch 1") and (v / "inbox/n2.md").exists()


async def test_stop_signal_finishes_the_batch_in_progress_and_applies_no_more(tmp_path):
    import asyncio
    from temporalio import activity
    (tmp_path / "v").mkdir(); v = mkvault(tmp_path / "v")
    started, release = asyncio.Event(), asyncio.Event()

    @activity.defn(name="apply_snapshotted_batch_activity")
    async def slow_apply(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal], state_path: str = "") -> dict[str, str]:
        started.set()
        await release.wait()
        return {p.id: apply_move(vault_path, p) for p in batch}

    env = await env_or_skip()
    async with env:
        async with Worker(env.client, task_queue=WRITE_QUEUE, workflows=[ApplyBatchesWorkflow],
                          activities=[a.conflicts_activity, slow_apply]):
            h = await env.client.start_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(str(v), str(tmp_path / "s.git"),
                           [mv("inbox/n1.md", "projects/n1.md"), mv("inbox/n2.md", "projects/n2.md")], batch_size=1, sync_check=False),
                id=str(uuid.uuid4()), task_queue=WRITE_QUEUE)
            await started.wait()
            await h.signal("halt")   # during batch 1
            release.set()
            res = await h.result()
    assert res.halted == "stopped by you" and len(res.results) == 1
    assert (v / "projects/n1.md").exists() and (v / "inbox/n2.md").exists(), "batch 1 finished, batch 2 never started"


async def test_stop_through_the_cli_keeps_the_snapshots_and_what_was_applied_can_be_undone(tmp_path, monkeypatch, capsys):
    """The real apply activity (snapshots, state) and the real `gardener stop`, then `gardener undo` of the one batch that ran."""
    import asyncio
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from gardener import stop, undo
    (tmp_path / "v").mkdir(); v = mkvault(tmp_path / "v"); g = str(tmp_path / "s.git")
    batch_done, release = asyncio.Event(), asyncio.Event()

    @activity.defn(name="apply_snapshotted_batch_activity")
    async def apply_then_wait(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal], state_path: str = "") -> dict[str, str]:
        out = await a.apply_snapshotted_batch_activity(git_dir, vault_path, batch_number, batch, state_path)
        batch_done.set()
        await release.wait()
        return out

    try:
        env = await WorkflowEnvironment.start_local()
    except Exception as e:
        import pytest
        pytest.skip(str(e))
    async with env:
        monkeypatch.setenv("TEMPORAL_ADDRESS", env.client.service_client.config.target_host)
        async with Worker(env.client, task_queue=WRITE_QUEUE, workflows=[ApplyBatchesWorkflow],
                          activities=[a.conflicts_activity, apply_then_wait]):
            h = await env.client.start_workflow(
                ApplyBatchesWorkflow.run,
                ApplyInput(str(v), g, [mv("inbox/n1.md", "projects/n1.md"), mv("inbox/n2.md", "projects/n2.md")], batch_size=1, sync_check=False),
                id=str(uuid.uuid4()), task_queue=WRITE_QUEUE)
            await batch_done.wait()
            for _ in range(50):   # the run shows up in the listing a moment after it starts
                capsys.readouterr()
                assert await stop.stop() == 0
                if "stopping 1 apply run(s)" in capsys.readouterr().out:
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("gardener stop never found the running apply")
            release.set()
            res = await h.result()
    assert res.halted == "stopped by you" and len(res.results) == 1
    assert (v / "projects/n1.md").exists() and (v / "inbox/n2.md").exists()
    log = subprocess.run(["git", "--git-dir", g, "log", "--format=%s"], capture_output=True, text=True).stdout.split("\n")
    assert [l.split(" [")[0] for l in log if l] == ["after batch 1", "before batch 1"], "no batch 2 snapshots: it never started"
    after = undo.batches(g)[0][0]
    undo.undo(str(v), g, after, apply=True)
    assert (v / "inbox/n1.md").exists() and not (v / "projects/n1.md").exists(), "undo puts the stopped run's batch back"
