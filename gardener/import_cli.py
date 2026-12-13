"""gardener import <source> [--since DATE] [--preview], and the schedule that keeps a source up to date."""
from __future__ import annotations
import argparse, asyncio, os, sys
from datetime import timedelta
from pathlib import Path

from temporalio.client import (Client, Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError, ScheduleIntervalSpec,
                               ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, ScheduleState)
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.service import RPCError, RPCStatusCode

from . import plugins
from .decisions import DecisionStore
from .import_activities import since_for, source_named
from .importing import local_date
from .import_flow import ImportInput, ImportWorkflow
from .llm import DEFAULT_MODEL
from .paths import HOME, vault_arg
from .run import flags_to_input, make_parser
from .settings import load_settings
from .workflows import SLOW_QUEUE

EVERY = timedelta(minutes=30)
EVERYTHING = "2000-01-01"   # a bulk import takes the whole history unless told otherwise


def blocked(home: str) -> str:
    """Why config.json stops every import, or "". The workflow does nothing then, so say so up front."""
    conf = load_settings(home)
    if conf.get("automation", "on") != "on":
        return 'nothing will be imported while "automation" is "off" in config.json'
    if "create_note" not in conf.get("actions", ["create_note"]):
        return 'nothing will be imported: add "create_note" to "actions" in config.json'
    return ""


def schedule_id(source: str) -> str:
    return f"gardener-import-{source}"


def base_input(vault: str, home: str):
    return flags_to_input(make_parser().parse_args(
        ["links", "--vault", vault, "--home", home, "--apply", "--llm", DEFAULT_MODEL]))


def build_schedule(source: str, vault: str, home: str, paused: bool) -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(ImportWorkflow.run, ImportInput(base_input(vault, home), source),
                                           id=f"{schedule_id(source)}-run", task_queue=SLOW_QUEUE),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=EVERY, offset=timedelta(minutes=12))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused, note="imports new items"))


async def _client() -> Client:
    return await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))


async def install_schedule(source: str, vault: str, home: str) -> str:
    """Create the schedule, or enable the one there is. Returns what happened, in words."""
    client = await _client()
    try:
        await client.create_schedule(schedule_id(source), build_schedule(source, vault, home, paused=False))
        return f"scheduled every {EVERY.seconds // 60} minutes"
    except ScheduleAlreadyRunningError:
        await client.get_schedule_handle(schedule_id(source)).unpause(note="enabled by signing in")
        return "schedule enabled"


async def remove_schedule(source: str) -> str:
    try:
        await (await _client()).get_schedule_handle(schedule_id(source)).delete()
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:
            raise
    return "schedule removed"


def bulk_request(source: str, vault: str, home: str, since: str = EVERYTHING) -> dict:
    """How a bulk import is started, by hand or by signing in. One at a time per source."""
    return {"arg": ImportInput(base_input(vault, home), source, since, bulk=True), "id": f"gardener-import-{source}-bulk",
            "task_queue": SLOW_QUEUE, "id_reuse_policy": WorkflowIDReusePolicy.ALLOW_DUPLICATE}


async def start_bulk(source: str, vault: str, home: str) -> str:
    """Start importing everything and return at once; the worker does it."""
    if why := blocked(home):
        return why
    await (await _client()).start_workflow(ImportWorkflow.run, id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                                           **bulk_request(source, vault, home))
    return "importing everything you have now (`gardener status` shows progress)"


async def _preview(source: str, home: str, state: str, since: str) -> None:
    store = DecisionStore(state)
    try:
        seen = store.imported(source)
    finally:
        store.close()
    async with source_named(home, source).open() as session:
        items = await session.list_new(since_for(state, source, since), seen)
    for i in items:
        print(f"{local_date(i.date)}  {i.title or '(untitled)'}{'' if i.ready else '  (not final yet: later)'}")
    print(f"{sum(i.ready for i in items)} would be imported. Nothing was changed.")
    if why := blocked(home):
        print(f"Note: {why}.")


async def _import(source: str, vault: str, home: str, since: str) -> int:
    if why := blocked(home):
        print(why, file=sys.stderr)
        return 1
    client = await _client()
    print("Importing. This needs a running worker (`gardener status` shows it).", flush=True)
    result = await client.execute_workflow(ImportWorkflow.run, **bulk_request(source, vault, home, since))
    made = [p for p in result if p.status == "applied"]
    for p in made:
        print(f"added {p.target}")
    if not result:
        print("Nothing new to import.")
        return 0
    print(f"{len(made)} imported" + (f", {len(result) - len(made)} not (see `gardener history skipped`)" if len(result) > len(made) else ""))
    return 0


def main(argv: list[str]) -> int:
    sources = sorted({n for p in plugins.load() for n in p.sources})
    ap = argparse.ArgumentParser(prog="gardener import", description="Bring past items in from a plugin's source")
    ap.add_argument("source", choices=sources)
    ap.add_argument("--since", default="", help="only from this date, e.g. 2026-11-01 (default: everything)")
    ap.add_argument("--preview", action="store_true", help="list what would be imported; change nothing")
    ap.add_argument("--home", default=HOME)
    vault_arg(ap)
    a = ap.parse_args(argv)
    home = str(Path(a.home).expanduser())
    since = a.since or EVERYTHING
    vault = str(Path(a.vault).expanduser())
    try:
        if a.preview:
            asyncio.run(_preview(a.source, home, f"{home}/state.db", since))
            return 0
        return asyncio.run(_import(a.source, vault, home, since))
    except Exception as e:  # a sign-in problem or a server that is not there is an ordinary situation, not a traceback
        print(f"import failed: {getattr(e, 'cause', None) or e}", file=sys.stderr)
        return 1
