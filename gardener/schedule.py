"""Temporal Schedules for Gardener.

  python -m gardener.schedule install --vault ~/Vault     create/update the schedules below
                                                             (new ones start enabled; --paused: none do)
  python -m gardener.schedule list
  python -m gardener.schedule enable gardener-propagate       start one (the LLM ones call the Anthropic API on vault content)
  python -m gardener.schedule disable gardener-propagate
  python -m gardener.schedule run briefing                    run one now (the morning briefing is created paused: `enable briefing` turns it on)

The Claude jobs (links, propagate) start enabled only when a Claude credential works; they send note excerpts to the Anthropic API.
A scheduled run plans and applies what passes the rule in decisions.py; nobody is asked. Overlap is SKIP, so a job never
runs twice at once.
Each run re-indexes the vault first and reads config.json as it is when the run starts."""
from __future__ import annotations
import argparse, asyncio, sys
from datetime import timedelta
from pathlib import Path
from temporalio.client import (Client, Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError, ScheduleCalendarSpec, ScheduleIntervalSpec,
                               ScheduleOverlapPolicy, ScheduleRange, SchedulePolicy, ScheduleSpec, ScheduleState, ScheduleUpdate)
from .run import flags_to_input, make_parser
from .llm import DEFAULT_MODEL
from .workflows import SLOW_QUEUE, ReorgPlanWorkflow
from .paths import HOME, vault_arg, temporal_address
from . import plugins
from .settings import claude_allowed
from .briefing import SCHEDULE as BRIEFING, BriefingInput, BriefingWorkflow

# name -> (mode, interval, uses the Anthropic API)
PLANS = {
    "gardener-propagate": ("propagate", timedelta(minutes=30), True),
    "gardener-frontmatter": ("frontmatter", timedelta(days=1), False),
    "gardener-links": ("links", timedelta(days=7), True),
    "gardener-reorg": ("reorg", timedelta(days=1), False),
    "gardener-tags": ("tags", timedelta(days=1), False),
}


# staggered so the daily jobs do not all fire at the same instant
OFFSETS = {"gardener-propagate": timedelta(minutes=7), "gardener-frontmatter": timedelta(hours=1), "gardener-reorg": timedelta(hours=2),
           "gardener-tags": timedelta(hours=3), "gardener-links": timedelta(hours=4)}


def claude_works() -> bool:
    """Whether a Claude credential works. Asks for model metadata only: free, and no vault content is sent."""
    from .preflight import OK, check_anthropic
    return check_anthropic(DEFAULT_MODEL).level == OK


def build_schedules(vault: str, home: str = HOME, *, paused: bool = False, claude: bool = False,
                    rules_note: str = "Folder Rules.md") -> dict[str, Schedule]:
    """Jobs start enabled unless `paused`; those that call Claude also need `claude`."""
    out = {}
    for name, (mode, every, llm) in PLANS.items():
        inp = flags_to_input(make_parser().parse_args(
            [mode, "--vault", vault, "--home", home, "--apply", "--rules-note", rules_note, *(["--llm", DEFAULT_MODEL] if llm else [])]))  # config.json is merged in at run time
        off = paused or (llm and not claude)
        note = ("created paused" if off else "created enabled") + (": calls the Anthropic API on vault content" if llm else "")
        out[name] = Schedule(
            action=ScheduleActionStartWorkflow(ReorgPlanWorkflow.run, inp, id=f"{name}-run", task_queue=SLOW_QUEUE, static_summary=f"scheduled {mode} run"),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every, offset=OFFSETS.get(name, timedelta(0)))]),
            policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=timedelta(hours=1)),
            state=ScheduleState(paused=off, note=note))
    return out


def build_briefing(home: str = HOME) -> Schedule:
    """Weekdays at 7:30 local time. Always created paused: it spends money on Claude every morning, so turning it on is your decision."""
    import os
    zone = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1] if "zoneinfo/" in os.path.realpath("/etc/localtime") else "UTC"
    return Schedule(
        action=ScheduleActionStartWorkflow(BriefingWorkflow.run, BriefingInput(home), id=f"{BRIEFING}-run", task_queue=SLOW_QUEUE, static_summary="morning briefing"),
        spec=ScheduleSpec(calendars=[ScheduleCalendarSpec(hour=[ScheduleRange(7)], minute=[ScheduleRange(30)], day_of_week=[ScheduleRange(1, 5)])], time_zone_name=zone),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=timedelta(hours=3)),
        state=ScheduleState(paused=True, note="created paused: `gardener schedule enable briefing` (uses Claude every weekday morning)"))


async def _client() -> Client:
    return await Client.connect(temporal_address())


async def install(vault: str, home: str, rules_note: str = "Folder Rules.md", paused: bool = False) -> None:
    client = await _client()
    claude = not paused and claude_allowed(home) and await asyncio.to_thread(claude_works)
    created = []
    full = str(Path(vault).expanduser())
    wanted = build_schedules(full, home, paused=paused, claude=claude, rules_note=rules_note)
    wanted[BRIEFING] = build_briefing(home)
    wanted |= {name: build(full, home, paused) for name, build in plugins.schedules(home).items()}
    for name, sched in wanted.items():
        try:
            await client.create_schedule(name, sched)
            created.append(name)
            print(f"created {name} ({'paused' if sched.state.paused else 'enabled'})")
        except ScheduleAlreadyRunningError:
            def keep_pause(u, sched=sched):  # new action/spec, but whatever the user did with pause/unpause stays
                sched.state.paused = u.description.schedule.state.paused
                return ScheduleUpdate(schedule=sched)
            await client.get_schedule_handle(name).update(keep_pause)
            print(f"updated {name} (pause state kept)")
    llm = [n for n in created if n in PLANS and PLANS[n][2]]
    if created and not paused:
        print("Enabled jobs change notes by themselves; `gardener schedule disable <name>` stops one.")
    if llm and claude:
        print(f"{' and '.join(llm)} send excerpts of your notes to the Anthropic API.")
    elif llm and not paused:
        print(f"{' and '.join(llm)} stay paused until Claude is turned on: `gardener setup`.")


async def trigger(names: list[str]) -> None:
    """Run these schedules once now."""
    client = await _client()
    for n in names:
        await client.get_schedule_handle(n).trigger()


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
    i.add_argument("--paused", action="store_true", help="create new schedules paused instead of enabled")
    sub.add_parser("list")
    sub.add_parser("run", help="run a schedule once now, even if it is paused (gardener schedule run briefing)").add_argument("names", nargs="+", type=lambda n: n if n.startswith("gardener-") else f"gardener-{n}")
    known = {*PLANS, BRIEFING, *plugins.schedules()}

    def name(n: str) -> str:   # an import schedule can outlive its plugin, and must still be possible to pause
        for full in (n, f"gardener-{n}"):   # `gardener status` prints the short name
            if full in known or full.startswith("gardener-import-") and (full == n or n.startswith("import-")):
                return full
        raise argparse.ArgumentTypeError(f"unknown schedule {n!r}; one of: {', '.join(sorted(known))}")

    for c in ("enable", "disable"):
        sub.add_parser(c).add_argument("names", nargs="+", type=name)
    a = ap.parse_args(argv)
    asyncio.run({"install": lambda: install(a.vault, a.home, a.rules_note, a.paused), "list": list_all,
                 "run": lambda: trigger(a.names), "enable": lambda: set_paused(a.names, False), "disable": lambda: set_paused(a.names, True)}[a.cmd]())


if __name__ == "__main__":
    main(sys.argv[1:])
