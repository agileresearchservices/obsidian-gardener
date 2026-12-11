"""Temporal Schedules for Gardener.

  python -m gardener.schedule install --vault ~/Temporal     create/update the schedules below (all PAUSED)
  python -m gardener.schedule list
  python -m gardener.schedule enable gardener-propagate       start one (the LLM ones call the Anthropic API on vault content)
  python -m gardener.schedule disable gardener-propagate

Every scheduled run only PLANS: proposals go to Slack/the CLI and nothing is written without an approval. Overlap is
SKIP for planning only: proposals wait in a separate `<run id>-approve` workflow, so an undecided one never blocks the next run.
Each run re-indexes the vault first and reads config.json as it is when the run starts."""
from __future__ import annotations
import argparse, asyncio, os, sys
from datetime import timedelta
from pathlib import Path
from temporalio.client import (Client, Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError, ScheduleIntervalSpec,
                               ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, ScheduleState, ScheduleUpdate)
from .run import flags_to_input, make_parser
from .llm import DEFAULT_MODEL
from .workflows import SLOW_QUEUE, ReorgPlanWorkflow, ReviewInput, ReviewRejectionsWorkflow, SummaryInput, WeeklySummaryWorkflow
from .paths import HOME, vault_arg

# name -> (mode, interval, uses the Anthropic API)
PLANS = {
    "gardener-propagate": ("propagate", timedelta(minutes=30), True),
    "gardener-frontmatter": ("frontmatter", timedelta(days=1), False),
    "gardener-links": ("links", timedelta(days=7), True),
    "gardener-reorg": ("reorg", timedelta(days=1), False),
    "gardener-tags": ("tags", timedelta(days=1), False),
}


# staggered so the daily jobs do not all fire (and post a Slack digest) at the same instant
OFFSETS = {"gardener-propagate": timedelta(minutes=7), "gardener-frontmatter": timedelta(hours=1), "gardener-reorg": timedelta(hours=2),
           "gardener-tags": timedelta(hours=3), "gardener-links": timedelta(hours=4)}


def build_schedules(vault: str, home: str = HOME, *, paused: bool = True, rules_note: str = "Folder Rules.md") -> dict[str, Schedule]:
    out = {}
    for name, (mode, every, llm) in PLANS.items():
        inp = flags_to_input(make_parser().parse_args(
            [mode, "--vault", vault, "--home", home, "--apply", "--rules-note", rules_note, *(["--llm", DEFAULT_MODEL] if llm else [])]))  # config.json is merged in at run time
        note = "created paused" + (": calls the Anthropic API on vault content once enabled" if llm else "")
        out[name] = Schedule(
            action=ScheduleActionStartWorkflow(ReorgPlanWorkflow.run, inp, id=f"{name}-run", task_queue=SLOW_QUEUE),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every, offset=OFFSETS.get(name, timedelta(0)))]),
            policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            state=ScheduleState(paused=paused, note=note))
    out["gardener-summary"] = Schedule(            # a weekly count-only Slack line: what the automation did (no API calls, no vault content)
        action=ScheduleActionStartWorkflow(WeeklySummaryWorkflow.run, SummaryInput(home), id="gardener-summary-run", task_queue=SLOW_QUEUE),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=7), offset=timedelta(hours=9))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused, note="created paused: posts one count-only line a week"))
    out["gardener-review"] = Schedule(             # annotates your rejections (only acts when `review_rejections` is true in config.json)
        action=ScheduleActionStartWorkflow(ReviewRejectionsWorkflow.run, ReviewInput(home, vault), id="gardener-review-run", task_queue=SLOW_QUEUE),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=1), offset=timedelta(hours=5))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused, note="created paused: sends excerpts of non-private rejected notes to the Anthropic API once review_rejections is on"))
    return out


async def _client() -> Client:
    return await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))


async def install(vault: str, home: str, rules_note: str = "Folder Rules.md") -> None:
    client = await _client()
    for name, sched in build_schedules(str(Path(vault).expanduser()), home, rules_note=rules_note).items():
        try:
            await client.create_schedule(name, sched)
            print(f"created {name} (paused)")
        except ScheduleAlreadyRunningError:
            def keep_pause(u, sched=sched):  # new action/spec, but whatever the user did with pause/unpause stays
                sched.state.paused = u.description.schedule.state.paused
                return ScheduleUpdate(schedule=sched)
            await client.get_schedule_handle(name).update(keep_pause)
            print(f"updated {name} (pause state kept)")


async def set_paused(names: list[str], paused: bool) -> None:
    client = await _client()
    for n in names:
        h = client.get_schedule_handle(n)
        await (h.pause(note="paused by gardener.schedule") if paused else h.unpause(note="enabled by gardener.schedule"))
        print(f"{n}: {'paused' if paused else 'enabled'}")


async def schedule_states(client) -> dict[str, bool]:
    """{schedule id: paused} for every Gardener schedule."""
    out: dict[str, bool] = {}
    async for s in await client.list_schedules():
        if s.id.startswith("gardener-"):
            out[s.id] = (await client.get_schedule_handle(s.id).describe()).schedule.state.paused
    return out


async def list_all() -> None:
    for name, paused in (await schedule_states(await _client())).items():
        print(f"{name:24} {'paused' if paused else 'ENABLED'}")


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install"); vault_arg(i); i.add_argument("--home", default=HOME); i.add_argument("--rules-note", default="Folder Rules.md")
    sub.add_parser("list")
    for c in ("enable", "disable"):
        sub.add_parser(c).add_argument("names", nargs="+", choices=sorted([*PLANS, "gardener-summary", "gardener-review"]))
    a = ap.parse_args(argv)
    asyncio.run({"install": lambda: install(a.vault, a.home, a.rules_note), "list": list_all,
                 "enable": lambda: set_paused(a.names, False), "disable": lambda: set_paused(a.names, True)}[a.cmd]())


if __name__ == "__main__":
    main(sys.argv[1:])
