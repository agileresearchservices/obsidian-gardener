"""gardener demo: every feature, end to end, on a throwaway sample vault. Nothing of yours is read or changed.

  gardener demo [--offline] [--keep]

Builds a small vault in a temp folder, starts a private Temporal server and worker inside this process, runs all five jobs,
and checks what each one did: preview, apply, the per-run log line, file changes, undo, hand reverts, history, and that the
private folder is never changed or sent anywhere. It ends with a pass/fail list and exits 1 if anything failed.

`links` and `propagate` use Claude: excerpts of the made-up sample notes are sent to the Anthropic API (a few small calls;
a batch usually takes a few minutes). `--offline` leaves those two out: no sign-in, no network. The temp folder is deleted
afterwards unless --keep."""
from __future__ import annotations
import argparse, asyncio, dataclasses, difflib, json, logging, shutil, sys, tempfile, uuid
from pathlib import Path
from . import history, undo
from .decisions import skip_reason
from .models import Proposal

JOBS = ("frontmatter", "tags", "reorg", "links", "propagate")
CANARY = "PRIVATE-CANARY-7731"     # only ever written inside Private/: it must never appear in a request to Claude


def _write(v: Path, rel: str, text: str) -> None:
    (v / rel).parent.mkdir(parents=True, exist_ok=True)
    (v / rel).write_text(text)


def build_sample(v: Path) -> None:
    """The base vault (tests/test_golden.py records the planners' proposals on exactly this)."""
    def w(rel: str, text: str) -> None:
        _write(v, rel, text)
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


def build_features(v: Path) -> None:
    """Notes that give each job something it is sure enough to do."""
    def note(rel: str, tags: str, body: str) -> None:
        _write(v, rel, "---\n" + (f"tags: [{tags}]\n" if tags else "") + f"status: active\n---\n{body}\n")
    # tags: the only untagged note in a folder where every other note is #recipe, and its title says so
    for kind in ("Sourdough", "Rye", "Focaccia", "Bagel"):
        note(f"Recipes/{kind} Recipe.md", "recipe", f"{kind}: flour, water, salt. Knead, rest and bake.")
    note("Recipes/Lentil Soup Recipe.md", "", "Lentils, onion, cumin. Simmer for forty minutes.")
    # reorg: a loose inbox note with two links and a tag that all point to Projects/
    note("inbox/Apollo Retro.md", "projects, apollo", "Retro actions from [[Apollo Plan 4]] and [[Apollo Plan 5]].")
    # links: one note names the other in plain text, and they share a subject and a rare tag
    note("Guides/Onboarding Checklist.md", "onboarding",
         "Onboarding checklist for a new hire: order the laptop, create accounts, set up VPN access, book the security training.")
    note("Guides/New Hire Week One.md", "onboarding",
         "Week one for a new hire. Work through the Onboarding Checklist: laptop, accounts, VPN access and security training.")
    # propagate: a process that a later note (written during the demo) will change
    note("Processes/Expense Approval.md", "process",
         "# Expense Approval\n\n## Approval\nExpense claims are approved by email to Ann Lee. Attach receipts to the email.\n\n## Payment\nApproved claims are paid monthly.")
    note("Private/Expense Notes.md", "process",
         f"{CANARY}: confidential expense claims approval by email to Ann Lee, receipts attached.")


# Without Ollama the search score is lexical, so the decision names the note it changes (as a real one usually does).
DECISION = ("---\ntags: [process]\nstatus: active\n---\n# Expense tool change\n\nDecided today, changing Expense Approval: expense claims "
            "are now approved in the Finance Portal, not by email to Ann Lee. Attach receipts to the claim in the Finance Portal.\n")


def _files(v: Path) -> dict[str, str]:
    return {p.relative_to(v).as_posix(): p.read_text() for p in sorted(v.rglob("*.md"))}


def _diff(before: dict[str, str], after: dict[str, str]) -> None:
    gone, new = [p for p in before if p not in after], [p for p in after if p not in before]
    for old in list(gone):
        same = next((p for p in new if after[p] == before[old]), None)
        if same:
            print(f"    moved   {old} -> {same}")
            gone.remove(old); new.remove(same)
    for p in gone:
        print(f"    removed {p}")
    for p in new:
        print(f"    added   {p}")
    for p in before:
        if p in after and before[p] != after[p]:
            print(f"    changed {p}")
            for line in list(difflib.unified_diff(before[p].splitlines(), after[p].splitlines(), lineterm="", n=0))[2:]:
                if not line.startswith("@@"):
                    print(f"      {line}")


def _show(props: list[Proposal], actions) -> None:
    order = ("applied", "would_apply", "skipped", "deferred")
    skipped = 0
    for p in sorted(props, key=lambda p: (order.index(p.status) if p.status in order else len(order), -p.confidence, p.id)):
        if p.status == "skipped":
            skipped += 1
            if skipped > 5:
                continue
        why = skip_reason(p, actions) if p.status == "skipped" else p.reason
        print(f"    {p.status:<11} {p.action:<15} {p.confidence:<5g} {p.id.split(':', 1)[1][:70]}\n{'':16}{why[:150]}")
    if skipped > 5:
        print(f"    ...and {skipped - 5} more skipped (`gardener history skipped` lists them)")
    if not props:
        print("    no proposals")


@dataclasses.dataclass
class Sent:
    """Every request made to Claude, so the demo can show how many there were and check what was in them."""
    requests: list[str] = dataclasses.field(default_factory=list)

    def __enter__(self) -> "Sent":
        from anthropic.resources.messages.batches import Batches
        from anthropic.resources.messages.messages import Messages
        self.originals = [(Messages, "create", Messages.create), (Batches, "create", Batches.create)]
        for cls, name, original in self.originals:
            def recording(this, *args, _original=original, **kwargs):
                self.requests.append(json.dumps(kwargs, default=str))
                return _original(this, *args, **kwargs)
            setattr(cls, name, recording)
        return self

    def __exit__(self, *exc) -> None:
        for cls, name, original in self.originals:
            setattr(cls, name, original)


class Demo:
    def __init__(self, root: Path, client, sent: Sent) -> None:
        from .workflows import SLOW_QUEUE
        self.vault, self.home, self.client, self.sent, self.queue = root / "vault", root / "home", client, sent, SLOW_QUEUE
        self.git, self.state = str(self.home / "snapshots.git"), str(self.home / "state.db")
        self.checks: list[tuple[bool, str]] = []
        self.proposals: list[Proposal] = []

    def check(self, ok, text: str) -> None:
        self.checks.append((bool(ok), text))
        print(f"  [{'PASS' if ok else 'FAIL'}] {text}")

    async def run(self, job: str, *flags: str, show: bool = True) -> list[Proposal]:
        """One run of a job, as `gardener run` would start it; prints the proposals and what changed in the vault."""
        from . import run
        from .llm import DEFAULT_MODEL
        from .workflows import ReorgPlanWorkflow
        llm = ["--llm"] if job in ("links", "propagate") else []
        a = run.make_parser().parse_args([job, "--vault", str(self.vault), "--home", str(self.home), "--quiet-minutes", "0", *llm, *flags])
        if job == "propagate":
            a.llm = DEFAULT_MODEL
        inp = dataclasses.replace(run.build_input(a), ollama_url="", batch_poll_minutes=1)
        print(f"\n  $ gardener run {' '.join([job, *llm, *flags])}")
        before = _files(self.vault)
        handle = await self.client.start_workflow(ReorgPlanWorkflow.run, inp, id=f"demo-{job}-{uuid.uuid4().hex[:6]}", task_queue=self.queue)
        result = asyncio.ensure_future(handle.result())
        for minute in range(1, 31):
            done, _ = await asyncio.wait([result], timeout=60)
            if done:
                break
            print(f"    still waiting for Claude ({minute} min)...", flush=True)
        else:
            result.cancel()
            await handle.terminate("demo gave up")
            raise RuntimeError(f"{job} did not finish in 30 minutes")
        props = result.result()
        self.proposals += props
        if show:
            _show(props, inp.actions)
        _diff(before, _files(self.vault))
        return props

    def batches(self) -> list[str]:
        return [sha for sha, _, _ in undo.batches(self.git, 100)]

    def undo(self, since: list[str]) -> None:
        """Undo every batch applied after `since` was read, newest first."""
        for sha in [s for s in self.batches() if s not in since]:
            print(f"\n  $ gardener undo {sha[:8]} --apply")
            for line in undo.undo(str(self.vault), self.git, sha, apply=True, state_path=self.state):
                print(f"    {line}")

    def history(self, *args: str) -> None:
        print(f"\n  $ gardener history {' '.join(args)}")
        history.main([*args, "--state", self.state])

    async def frontmatter(self) -> None:
        before = _files(self.vault)
        props = await self.run("frontmatter", "--preview")
        self.check(any(p.status == "would_apply" for p in props) and _files(self.vault) == before, "preview proposes changes and writes nothing")
        mark = self.batches()
        props = await self.run("frontmatter", show=False)
        self.check(any(p.status == "applied" for p in props) and _files(self.vault) != before, "frontmatter fills missing keys")
        self.undo(mark)
        self.check(_files(self.vault) == before, "undo puts every file back exactly")
        again = await self.run("frontmatter", show=False)
        self.check(not any(p.status == "applied" for p in again), "what you undo is not redone")

    async def tags(self) -> None:
        soup = self.vault / "Recipes/Lentil Soup Recipe.md"
        untagged = soup.read_text()
        props = await self.run("tags")
        done = {p.action for p in props if p.status == "applied"}
        self.check("rename_tag" in done, "tags merges two spellings of one tag")
        self.check("add_tag" in done and "recipe" in soup.read_text().split("---")[1], "tags adds a missing tag")
        self.check(any(p.status == "skipped" for p in props), "a guess below its confidence floor is skipped")
        print("\n  (putting Lentil Soup Recipe.md back by hand)")
        soup.write_text(untagged)
        await self.run("tags", show=False)
        self.check(soup.read_text() == untagged, "a change you revert by hand is not made again")

    async def reorg(self) -> None:
        src, dst = self.vault / "inbox/Apollo Retro.md", self.vault / "Projects/Apollo Retro.md"
        mark = self.batches()
        props = await self.run("reorg")
        self.check(dst.exists() and not src.exists(), "reorg moves a note with enough evidence")
        self.check(any(p.status == "skipped" for p in props), "moves with weak evidence are held back")
        self.undo(mark)
        self.check(src.exists() and not dst.exists(), "undo moves the note back")
        await self.run("reorg", show=False)
        self.check(src.exists(), "an undone move is not redone")
        self.history("release", "move:inbox/Apollo Retro.md")
        await self.run("reorg", show=False)
        self.check(dst.exists(), "`history release` lets it be proposed again")

    async def links(self) -> None:
        before, asked = _files(self.vault), len(self.sent.requests)
        mark = self.batches()
        props = await self.run("links")
        applied = [p for p in props if p.status == "applied"]
        self.check(len(self.sent.requests) > asked, "links asks Claude to judge the candidates")
        self.check(applied and all(p.payload.get("judged") for p in applied), "links adds only links Claude kept")
        self.undo(mark)
        self.check(applied and _files(self.vault) == before, "undo removes the added links")
        again = await self.run("links", show=False)
        self.check(applied and not {p.id for p in applied} & {p.id for p in again if p.status == "applied"}, "an undone link is not added again")

    async def propagate(self) -> None:
        asked = len(self.sent.requests)
        first = await self.run("propagate")
        self.check(not first and len(self.sent.requests) == asked, "the first propagate run only records a baseline: no Claude call")
        print("\n  (writing a new note, Decisions/Expense Tool Change.md)")
        _write(self.vault, "Decisions/Expense Tool Change.md", DECISION)
        target = self.vault / "Processes/Expense Approval.md"
        old, mark = target.read_text(), self.batches()
        props = await self.run("propagate")
        self.check(len(self.sent.requests) > asked, "propagate asks Claude which older notes the new one changes")
        added = any(p.status == "applied" and p.action == "add_addendum" for p in props) and "Expense Tool Change" in target.read_text()
        self.check(added, "the outdated note gets a dated addendum")
        self.undo(mark)
        self.check(added and target.read_text() == old, "undo removes the addendum")
        print("\n  (editing the decision note again)")
        _write(self.vault, "Decisions/Expense Tool Change.md", DECISION + "Claims over 500 also need a second approver.\n")
        await self.run("propagate")
        self.check(added and target.read_text() == old, "an undone addendum is not added again for that pair")

    async def finish(self, jobs: tuple[str, ...]) -> None:
        print("\n== everything again, with nothing edited ==")
        for job in jobs:                       # let anything newly possible happen once
            await self.run(job, show=False)
        settled = _files(self.vault)
        for job in jobs:
            await self.run(job, show=False)
        self.check(_files(self.vault) == settled, "running again changes nothing")
        print("\n== history ==")
        for args in (("summary",), ("stats",), ("log", "--all"), ("why", "Apollo Retro"), ("skipped", "--limit", "8")):
            self.history(*args)


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener demo", description=__doc__.splitlines()[0])
    ap.add_argument("--offline", action="store_true", help="leave out links and propagate: no Claude, no network")
    ap.add_argument("--keep", action="store_true", help="keep the sample vault afterwards")
    opts = ap.parse_args(argv)
    exe = shutil.which("temporal")
    if not exe:
        print("the demo needs the Temporal CLI: `brew install temporal` (macOS) or https://docs.temporal.io/cli", file=sys.stderr)
        return 1
    jobs = JOBS[:3] if opts.offline else JOBS
    if not opts.offline:
        from . import preflight
        from .llm import DEFAULT_MODEL
        claude = preflight.check_anthropic(DEFAULT_MODEL)
        if claude.level != preflight.OK:
            print(f"cannot reach Claude: {claude.detail}\nor run `gardener demo --offline` to try the three jobs that do not use it", file=sys.stderr)
            return 1
        print(f"Claude: {claude.detail}. Excerpts of the made-up sample notes will be sent to the Anthropic API.")
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from . import attributes, worker as gw
    from .workflows import ApplyBatchesWorkflow, LLM_QUEUE, ReorgPlanWorkflow, SLOW_QUEUE, WRITE_QUEUE
    root = Path(tempfile.mkdtemp(prefix="gardener-demo-"))
    vault, home = root / "vault", root / "home"
    vault.mkdir(); home.mkdir()
    build_sample(vault); build_features(vault)
    (home / "config.json").write_text(json.dumps({"no_llm_folders": ["Private"], "frontmatter_defaults": {"status": "current"}, "sync_check": False}))
    private = {p: p.read_bytes() for p in (vault / "Private").iterdir()}
    print(f"sample vault: {vault}\n(your own vault and settings are not touched; everything here is deleted at the end)")
    print("starting a private Temporal server and worker...")
    env = await WorkflowEnvironment.start_local(dev_server_existing_path=exe)
    workers, tasks = [], []
    # show the worker's one line per run where it happens
    log, shown = logging.getLogger("gardener.activities"), logging.StreamHandler(sys.stdout)
    shown.setFormatter(logging.Formatter("    worker log: %(message)s"))
    level = log.level
    log.addHandler(shown); log.setLevel(logging.INFO)
    try:
        await attributes.ensure(env.client)
        workers = [Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow], activities=gw.READ),
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=gw.WRITE), Worker(env.client, task_queue=LLM_QUEUE, activities=gw.LLM)]
        tasks = [asyncio.create_task(w.run()) for w in workers]
        await asyncio.sleep(1)
        with Sent() as sent:
            demo = Demo(root, env.client, sent)
            for job in jobs:
                print(f"\n== {job} ==")
                try:
                    await getattr(demo, job)()
                except Exception as e:  # noqa: BLE001 - report it and go on to the next job
                    demo.check(False, f"{job} stopped: {type(e).__name__}: {e}")
            await demo.finish(jobs)
            print("\n== private folder ==")
            demo.check({p: p.read_bytes() for p in (vault / "Private").iterdir()} == private, "private notes are byte-for-byte unchanged")
            demo.check(not any("Private/" in p.id for p in demo.proposals), "nothing under Private/ was proposed")
            if not opts.offline:
                demo.check(sent.requests and not any(CANARY in r or "250000" in r or "Private/" in r for r in sent.requests),
                           f"none of the {len(sent.requests)} request(s) to Claude contained private text")
        failed = sum(not ok for ok, _ in demo.checks)
        print("\n== result ==")
        for ok, text in demo.checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {text}")
        print(f"{len(demo.checks) - failed} passed, {failed} failed" + ("; links and propagate were not run (--offline)" if opts.offline else ""))
        from .cli import QUICKSTART
        print("\nTry it on your own vault:\n  gardener init --vault ~/YourVault --private <a sensitive folder>\n" + QUICKSTART.replace("next:\n", ""))
        return 1 if failed else 0
    finally:
        log.removeHandler(shown); log.setLevel(level)
        for w in workers:
            await w.shutdown()
        await asyncio.gather(*tasks, return_exceptions=True)
        await env.shutdown()
        if opts.keep:
            print(f"\nkept {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
