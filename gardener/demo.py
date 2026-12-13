"""gardener demo: the whole flow on a throwaway sample vault. Nothing of yours is read or changed.

  gardener demo [--keep]

Builds a small vault in a temp folder, starts a private Temporal server and worker inside this process, runs three jobs
(frontmatter, tags, reorg), shows what was applied and what was skipped and why, then undoes one batch and shows that it is not
redone. No API key, no network. The temp folder is deleted afterwards unless --keep."""
from __future__ import annotations
import asyncio, dataclasses, json, shutil, sys, tempfile, uuid
from collections import Counter
from pathlib import Path
from . import undo
from .decisions import skip_reason
from .models import Proposal

JOBS = ("frontmatter", "tags", "reorg")


def build_sample(v: Path) -> None:
    def w(rel: str, text: str) -> None:
        (v / rel).parent.mkdir(parents=True, exist_ok=True)
        (v / rel).write_text(text)
    w("Folder Rules.md", "# Folder Rules\n\n## Folders\n- Projects: active work\n- People\n- Articles\n\n## Never move\n- Private\n")
    for i in range(6):
        w(f"Projects/Apollo Plan {i}.md", "---\ntags: [project, apollo]\n" + ("status: active\n" if i % 2 else "") + f"---\nApollo launch plan {i}: schedule, budget and risks.\n")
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


def _show(job: str, props: list[Proposal], actions) -> None:
    print(f"\n[{job}]")
    for status, label in (("applied", "applied"), ("skipped", "skipped"), ("deferred", "left for later")):
        some = [p for p in props if p.status == status]
        if not some:
            continue
        by = Counter(p.action for p in some)
        print(f"  {label}: " + ", ".join(f"{n} {a}" for a, n in sorted(by.items())))
        p = sorted(some, key=lambda p: p.id)[0]
        why = skip_reason(p, actions) if status == "skipped" else p.reason
        print(f"    e.g. {p.action} {p.id.split(':', 1)[1][:60]}\n         {why[:100]}")
    if not props:
        print("  nothing to do")


async def main(argv: list[str]) -> int:
    keep = "--keep" in argv
    exe = shutil.which("temporal")
    if not exe:
        print("the demo needs the Temporal CLI: `brew install temporal` (macOS) or https://docs.temporal.io/cli", file=sys.stderr)
        return 1
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from . import attributes, run, worker as gw
    from .workflows import ApplyBatchesWorkflow, LLM_QUEUE, ReorgPlanWorkflow, SLOW_QUEUE, WRITE_QUEUE
    root = Path(tempfile.mkdtemp(prefix="gardener-demo-"))
    vault, home = root / "vault", root / "home"
    vault.mkdir(); home.mkdir()
    build_sample(vault)
    (home / "config.json").write_text(json.dumps({"no_llm_folders": ["Private"], "frontmatter_defaults": {"status": "current"}, "sync_check": False}))
    secret = (vault / "Private/Salary.md").read_bytes()
    example = vault / "Projects/Apollo Plan 0.md"
    original = example.read_text()
    print(f"sample vault: {vault}\n(your own vault and settings are not touched; everything here is deleted at the end)")
    print("starting a private Temporal server and worker...")
    env = await WorkflowEnvironment.start_local(dev_server_existing_path=exe)
    workers, tasks = [], []
    try:
        await attributes.ensure(env.client)
        workers = [Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow], activities=gw.READ),
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=gw.WRITE), Worker(env.client, task_queue=LLM_QUEUE, activities=gw.LLM)]
        tasks = [asyncio.create_task(w.run()) for w in workers]
        await asyncio.sleep(1)

        async def job_run(job: str) -> tuple[list[Proposal], list[str]]:
            a = run.make_parser().parse_args([job, "--vault", str(vault), "--home", str(home)])
            inp = dataclasses.replace(run.build_input(a), ollama_url="")
            props = await asyncio.wait_for(env.client.execute_workflow(
                ReorgPlanWorkflow.run, inp, id=f"demo-{job}-{uuid.uuid4().hex[:6]}", task_queue=SLOW_QUEUE), 120)
            return props, inp.actions

        seen: list[Proposal] = []
        for job in JOBS:
            props, actions = await job_run(job)
            seen += props
            _show(job, props, actions)

        if example.read_text() != original:
            print(f"\n{example.relative_to(vault)} before:\n  " + original.replace("\n", "\n  ").rstrip() +
                  "\nafter:\n  " + example.read_text().replace("\n", "\n  ").rstrip())
        git, state = str(home / "snapshots.git"), str(home / "state.db")
        first = undo.batches(git, 100)[-1:]   # the oldest batch: the first frontmatter changes
        if first:
            print(f"\nundoing batch {first[0][0][:8]} (`gardener undo {first[0][0][:8]} --apply` on your own vault):")
            for line in undo.undo(str(vault), git, first[0][0], apply=True, state_path=state):
                print("  " + line)
            again, _ = await job_run("frontmatter")
            redone = sum(p.status == "applied" for p in again)
            print(f"running frontmatter again applied {redone}: what you undo is not redone")
        print(f"\nprivate folder untouched: {'yes' if (vault / 'Private/Salary.md').read_bytes() == secret else 'NO (this is a bug, please report it)'}; "
              f"nothing under Private/ was proposed: {'yes' if not any('Private/' in p.id for p in seen) else 'NO (this is a bug, please report it)'}")
        from .cli import QUICKSTART
        print("\nTry it on your own vault:\n  gardener init --vault ~/YourVault --private <a sensitive folder>\n" + QUICKSTART.replace("next:\n", ""))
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
