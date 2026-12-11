"""Temporal Schedules for Gardener.

  python -m gardener.schedule install --vault ~/Temporal     create/update the schedules below (all PAUSED)
  python -m gardener.schedule list
  python -m gardener.schedule enable gardener-propagate       start one (the LLM ones call the Anthropic API on vault content)
  python -m gardener.schedule disable gardener-propagate
  python -m gardener.schedule drift <vault> <reports>         the original weekly drift report

Every scheduled run only PLANS: proposals go to Slack/the CLI and nothing is written without an approval. Overlap is
SKIP, so a run still waiting for approval is never stacked with the next one. Each run re-indexes the vault first."""
from __future__ import annotations
import argparse, asyncio, os, sys
from datetime import timedelta
from pathlib import Path
from temporalio.client import (Client, Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError, ScheduleIntervalSpec,
                               ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, ScheduleState, ScheduleUpdate)
from .run import build_input
from .workflows import SLOW_QUEUE, DriftDetectorWorkflow, DriftInput, ReorgPlanWorkflow

LLM = "claude-haiku-5-5"
# name -> (mode, interval, uses the Anthropic API)
PLANS = {
    "gardener-propagate": ("propagate", timedelta(minutes=30), True),
    "gardener-frontmatter": ("frontmatter", timedelta(days=1), False),
    "gardener-links": ("links", timedelta(days=7), True),
    "gardener-reorg": ("reorg", timedelta(days=1), False),
}


def _args(vault: str, home: str, mode: str, llm: bool) -> argparse.Namespace:
    return argparse.Namespace(vault=vault, home=home, mode=mode, ollama_url="http://localhost:11434", llm=LLM if llm else "", apply=True,
                              min_score=None, include_existing=False, no_llm_folder=[], fm_default=[], auto_approve=[], slack_channel="",
                              quiet_minutes=10, max_notes=20)


def build_schedules(vault: str, home: str = "~/.gardener", *, paused: bool = True) -> dict[str, Schedule]:
    out = {}
    for name, (mode, every, llm) in PLANS.items():
        inp = build_input(_args(vault, home, mode, llm))
        note = "created paused" + (": calls the Anthropic API on vault content once enabled" if llm else "")
        out[name] = Schedule(
            action=ScheduleActionStartWorkflow(ReorgPlanWorkflow.run, inp, id=f"{name}-run", task_queue=SLOW_QUEUE),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every)]),
            policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            state=ScheduleState(paused=paused, note=note))
    return out


async def _client() -> Client:
    return await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))


async def install(vault: str, home: str) -> None:
    client = await _client()
    for name, sched in build_schedules(str(Path(vault).expanduser()), home).items():
        try:
            await client.create_schedule(name, sched)
            print(f"created {name} (paused)")
        except ScheduleAlreadyRunningError:
            def keep_pause(u):  # new action/spec, but whatever the user did with pause/unpause stays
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


async def list_all() -> None:
    client = await _client()
    async for s in await client.list_schedules():
        if s.id.startswith("gardener-"):
            d = await client.get_schedule_handle(s.id).describe()
            print(f"{s.id:24} {'paused' if d.schedule.state.paused else 'ENABLED'}")


async def drift(vault: str, reports: str) -> None:
    client = await _client()
    await client.create_schedule("gardener-drift-weekly", Schedule(
        action=ScheduleActionStartWorkflow(DriftDetectorWorkflow.run, DriftInput(vault, reports), id="gardener-drift", task_queue=SLOW_QUEUE),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(days=7))])))


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install"); i.add_argument("--vault", required=True); i.add_argument("--home", default="~/.gardener")
    sub.add_parser("list")
    for c in ("enable", "disable"):
        sub.add_parser(c).add_argument("names", nargs="+", choices=sorted(PLANS))
    d = sub.add_parser("drift"); d.add_argument("vault"); d.add_argument("reports")
    a = ap.parse_args(argv)
    asyncio.run({"install": lambda: install(a.vault, a.home), "list": list_all,
                 "enable": lambda: set_paused(a.names, False), "disable": lambda: set_paused(a.names, True),
                 "drift": lambda: drift(a.vault, a.reports)}[a.cmd]())


if __name__ == "__main__":
    main(sys.argv[1:])
