"""gardener demo: the whole flow on a throwaway sample vault. Nothing of yours is read or changed.

  gardener demo [--keep]

Builds a small vault in a temp folder, starts a private Temporal server and worker inside this process, plans three jobs
(frontmatter, tags, reorg), shows the proposals with their reasons, approves the frontmatter ones, applies them with a snapshot, and
shows how to undo. No Slack, no API key, no network. The temp folder is deleted afterwards unless --keep."""
from __future__ import annotations
import asyncio, dataclasses, json, shutil, sys, tempfile, uuid
from collections import Counter
from pathlib import Path
from . import undo
from .models import Proposal

JOBS = ("frontmatter", "tags", "reorg")


def build_sample(v: Path) -> None:
    def w(rel: str, text: str) -> None:
        (v / rel).parent.mkdir(parents=True, exist_ok=True)
        (v / rel).write_text(text)
    w("Folder Rules.md", "# Folder Rules\n\n## Folders\n- Projects: active work\n- People\n- Articles\n\n## Never move\n- Private\n")
    for i in range(6):
        w(f"Projects/Apollo Plan {i}.md", f"---\ntags: [project, apollo]\n" + ("status: active\n" if i % 2 else "") + f"---\nApollo launch plan {i}: schedule, budget and risks.\n")
    for n in ("Ann Lee", "Bob Roy", "Cara Diaz"):
        w(f"People/{n}.md", f"---\ntags: [person]\nstatus: active\n---\n{n} works on Apollo.\n")
    for i in range(4):
        w(f"Articles/Rails Guide {i}.md", f"---\ntags: [rails, web]\nstatus: draft\n---\nGuide {i} to web frameworks.\n")
    w("Articles/Rail Safety.md", "---\ntags: [rail, web]\nstatus: draft\n---\nRail safety standards.\n")
    for i in range(3):
        w(f"Articles/Meeting Digest {i}.md", f"---\ntags: [meeting-notes]\nstatus: draft\n---\nWeekly digest {i}.\n")
    w("Articles/Meeting Digest X.md", "---\ntags: [meetingnotes]\nstatus: draft\n---\nWeekly digest X.\n")
    for i in range(4):
        w(f"Projects/Gemini Rollout {i}.md", f"---\nstatus: active\n---\nGemini rollout {i} notes.\n")
    for i in range(3):
        w(f"inbox/Apollo Followup {i}.md", f"---\ntags: [project, apollo]\n---\nFollow up on [[Apollo Plan {i}]], [[Apollo Plan {i + 1}]] and [[Ann Lee]].\n")
    w("inbox/Stray Thought.md", "Nothing links anywhere. A random thought.\n")
    w("Private/Salary.md", "SECRET: salary 250000\n")            # a private folder: never proposed, never sent anywhere


def _show(job: str, props: list[Proposal]) -> None:
    by = Counter(p.action for p in props)
    print(f"\n[{job}] {len(props)} proposal(s): " + (", ".join(f"{n} {a}" for a, n in sorted(by.items())) or "none"))
    seen: set[str] = set()
    for p in props:
        if p.action not in seen and len(seen) < 3:
            seen.add(p.action)
            print(f"    e.g. {p.action} {p.id.split(':', 1)[1][:60]}\n         why: {p.reason[:100]}")


async def main(argv: list[str]) -> int:
    keep = "--keep" in argv
    exe = shutil.which("temporal")
    if not exe:
        print("the demo needs the Temporal CLI: `brew install temporal` (macOS) or https://docs.temporal.io/cli", file=sys.stderr)
        return 1
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from . import attributes, run, worker as gw
    from .workflows import (ApplyBatchesWorkflow, ApprovalWorkflow, Decision, LLM_QUEUE, ReorgPlanWorkflow, ReviewRejectionsWorkflow,
                            SLOW_QUEUE, WRITE_QUEUE, WeeklySummaryWorkflow)
    root = Path(tempfile.mkdtemp(prefix="gardener-demo-"))
    vault, home = root / "vault", root / "home"
    vault.mkdir(); home.mkdir()
    build_sample(vault)
    (home / "config.json").write_text(json.dumps({"no_llm_folders": ["Private"], "frontmatter_defaults": {"status": "current"}, "sync_check": False}))
    secret = (vault / "Private/Salary.md").read_bytes()
    print(f"sample vault: {vault}\n(your own vault and settings are not touched; everything here is deleted at the end)")
    print("starting a private Temporal server and worker...")
    env = await WorkflowEnvironment.start_local(dev_server_existing_path=exe)
    workers, tasks = [], []
    try:
        await attributes.ensure(env.client)
        wfs = [ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow, WeeklySummaryWorkflow, ReviewRejectionsWorkflow]
        workers = [Worker(env.client, task_queue=SLOW_QUEUE, workflows=wfs, activities=gw.READ),
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=gw.WRITE), Worker(env.client, task_queue=LLM_QUEUE, activities=gw.LLM)]
        tasks = [asyncio.create_task(w.run()) for w in workers]
        await asyncio.sleep(1)
        handles: dict[str, object] = {}
        for job in JOBS:
            a = run.make_parser().parse_args([job, "--vault", str(vault), "--home", str(home)])
            inp = dataclasses.replace(run.build_input(a), ollama_url="")
            wid = f"demo-{job}-{uuid.uuid4().hex[:6]}"
            await env.client.start_workflow(ReorgPlanWorkflow.run, inp, id=wid, task_queue=SLOW_QUEUE)
            h = env.client.get_workflow_handle(wid + "-approve")
            for _ in range(240):
                try:
                    await h.describe(); break
                except Exception:
                    await asyncio.sleep(0.25)
            else:
                _show(job, []); continue
            handles[job] = h
            _show(job, await h.query(ApprovalWorkflow.pending))
        print("\nNothing has changed yet: every proposal above is waiting for a decision (`gardener approve list` shows them for real).")
        fm = handles.get("frontmatter")
        if fm:
            ids = [p.id for p in await fm.query(ApprovalWorkflow.pending)]
            example = next((i for i in sorted(ids) if i.startswith("fm:Projects/")), ids[0] if ids else None)
            changed = vault / example.split(":", 1)[1] if example else None
            before = changed.read_text() if changed else ""
            print(f"\napproving the {len(ids)} frontmatter proposals (a snapshot is taken before and after)...")
            await fm.signal(ApprovalWorkflow.decide, Decision(ids, True))
            await asyncio.wait_for(fm.result(), 120)
            if changed:
                print(f"\n{changed.relative_to(vault)} before:\n  " + before.replace("\n", "\n  ").rstrip() +
                      f"\nafter:\n  " + changed.read_text().replace("\n", "\n  ").rstrip())
            git = str(home / "snapshots.git")
            batches = undo.batches(git, 5)
            if batches:
                print(f"\nsnapshots: {len(batches)} batch(es) recorded. `gardener undo --list` shows them; `gardener undo {batches[0][0][:8]} --apply` reverses one.")
        proposed = [p.id for h in handles.values() for p in await h.query(ApprovalWorkflow.pending)]
        print(f"\nprivate folder untouched: {'yes' if (vault / 'Private/Salary.md').read_bytes() == secret else 'NO (this is a bug, please report it)'}; "
              f"nothing under Private/ was proposed: {'yes' if not any('Private/' in i for i in proposed) else 'NO (this is a bug, please report it)'}")
        print("\nTry it on your own vault:\n  gardener init --vault ~/YourVault --private <a sensitive folder>\n  gardener up            # in one terminal\n  gardener run tags      # in another, then: gardener approve list")
        return 0
    finally:
        for w in workers:
            await w.shutdown()
        await asyncio.gather(*tasks, return_exceptions=True)
        await env.shutdown()
        if keep:
            print(f"\nkept {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
