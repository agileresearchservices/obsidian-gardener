"""gardener: one command for everything. Each subcommand forwards to the module that does the work.

  gardener setup                                         guided set-up: asks, signs you in, starts everything; safe to repeat
  gardener uninstall                                     guided removal; your vault is never deleted
  gardener plugin list|add|remove [ui|wispr]             optional features
  gardener init --vault ~/Vault [--private Taxes ...]   write ~/.gardener/config.json (nothing in the vault is touched)
  gardener doctor                                        check what is installed and running, in plain words
  gardener status                                        one screen: running? what happened? did anything go wrong?
  gardener up                                            run Temporal (dev server) and the worker in this terminal
  gardener run tags|frontmatter|reorg|links|propagate    run one job now; what passes the rules is applied (--preview: write nothing)
  gardener history log|why|stats|skipped|release         what was applied or skipped, and why (see `gardener history`)
  gardener demo [--offline]                              every feature end to end on a throwaway vault (--offline: no Claude)
  gardener undo --list | <sha> [--apply]                 reverse an applied batch
  gardener schedule | service | watch | worker           unattended running (service: macOS), the file watcher
  gardener --version
"""
from __future__ import annotations
from .paths import temporal_address, TEMPORAL_PORT
import argparse, asyncio, inspect, json, os, shutil, socket, subprocess, sys, time
from pathlib import Path
from . import paths, plugins
from .privacy import find_entry, unmatched


QUICKSTART = """next:
  gardener setup                           # guided: sign-ins, background services, jobs
  or by hand:
  gardener up                              # terminal 1: Temporal and the worker
  gardener run frontmatter --preview       # terminal 2: what would it do? (also: tags, reorg)
  gardener run frontmatter                 # do it: what passes the rules is applied, with a snapshot
  gardener schedule install                # from here on it runs itself
  gardener history log                     # what changed
  gardener undo --list                     # not what you wanted? reverse a batch; it is not proposed again"""


def _call(fn, argv: list[str]) -> int:
    r = fn(argv)
    if inspect.iscoroutine(r):
        r = asyncio.run(r)
    return r if isinstance(r, int) else 0


def _forward(module: str):
    def go(argv: list[str]) -> int:
        import importlib
        return _call(importlib.import_module(f"gardener.{module}").main, argv)
    return go


def _rules_suggestion(vault: Path) -> str:
    folders = sorted(p.name for p in vault.iterdir() if p.is_dir() and not p.name.startswith("."))
    return "## Folders\n" + "\n".join(f"- {f}" for f in folders) + "\n## Never move\n"


def init(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener init", description="Write the config for a vault. Your notes are not touched.")
    paths.vault_arg(ap)
    ap.add_argument("--private", action="append", default=[], metavar="FOLDER", help="a top-level folder that must never be sent to an API or changed (repeatable)")
    ap.add_argument("--schedules", action="store_true", help="also install the schedules, enabled; Temporal must be running")
    ap.add_argument("--create-rules", action="store_true", help="create Folder Rules.md in the vault from its folders (the only thing init can write there)")
    a = ap.parse_args(argv)
    vault = Path(a.vault).expanduser().resolve()
    if not vault.is_dir():
        print(f"{vault} is not a folder", file=sys.stderr)
        return 1
    home = paths.home()
    paths.secure_home(create=True)
    f = home / "config.json"
    conf = json.loads(f.read_text()) if f.exists() else {}
    conf["vault"] = str(vault)
    named = [(entry, find_entry(str(vault), entry)) for entry in a.private]
    missing = [entry for entry, found in named if found is None]
    if missing:   # a typo here would silently protect nothing
        print(f"no such folder in the vault: {', '.join(map(repr, missing))}\ntop-level folders: {', '.join(sorted(p.name for p in vault.iterdir() if p.is_dir() and not p.name.startswith('.'))) or 'none'}\nnothing was written", file=sys.stderr)
        return 1
    conf["no_llm_folders"] = sorted({*conf.get("no_llm_folders", []), *(found for _, found in named)})
    for entry in unmatched(str(vault), conf["no_llm_folders"]):
        print(f"warning: private folder {entry!r} (already in config.json) matches nothing in the vault, so it protects nothing")
    f.write_text(json.dumps(conf, indent=2) + "\n")
    print(f"wrote {f}\n  vault: {vault}\n  private folders (never sent to an API or changed): {conf['no_llm_folders'] or 'none yet'}")
    if not conf["no_llm_folders"]:
        print("  tip: list sensitive folders now with `gardener init --private Taxes --private Medical`, before enabling an API key")
    rules = vault / "Folder Rules.md"
    if rules.exists():
        print("  Folder Rules.md exists: reorg will use it")
    elif a.create_rules:
        rules.write_text("# Folder Rules\n\n" + _rules_suggestion(vault))
        print("  created Folder Rules.md: edit it to the folders loose notes may be moved into")
    else:
        print("  reorg (moving loose notes) needs a Folder Rules.md; to create one from your folders: `gardener init --create-rules`")
    if a.schedules:
        try:
            from . import schedule
            asyncio.run(schedule.install(str(vault), paths.HOME))
            print("  schedules installed")
        except Exception as e:  # noqa: BLE001 - Temporal not running yet
            print(f"  could not install schedules ({type(e).__name__}): start Temporal with `gardener up`, then run `gardener schedule install`")
    print("\nGardener changes notes by itself: nothing asks you first. Every batch is snapshotted and `gardener undo` reverses it."
          '\nTo have it only plan and log, add "automation": "off" to config.json.')
    print("\n" + QUICKSTART + "\nNot ready to commit to a service? `gardener demo --offline` shows it on a sample vault first.")
    return 0


def doctor(argv: list[str]) -> int:
    from . import preflight
    extra = list(argv)
    if "--vault" not in extra and paths.vault_default():
        extra = ["--vault", paths.vault_default(), *extra]
    return preflight.main(["--sqlite-path", f"{paths.HOME}/index.db", "--write", *extra])


def _port_open(port: int = TEMPORAL_PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def up(argv: list[str]) -> int:
    """Temporal dev server (unless one is already running) and the worker, in this terminal. Ctrl-C stops both."""
    from . import worker
    temporal = None
    if not _port_open():
        exe = shutil.which("temporal")
        if not exe:
            print("the Temporal CLI is not installed: `brew install temporal` (macOS) or https://docs.temporal.io/cli", file=sys.stderr)
            return 1
        paths.home().mkdir(parents=True, exist_ok=True)
        temporal = subprocess.Popen([exe, *paths.temporal_server_args(paths.home() / "temporal.db")],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if _port_open():
                break
            time.sleep(0.5)
        else:
            temporal.terminate()
            print("Temporal did not start within 30 seconds", file=sys.stderr)
            return 1
        print(f"started Temporal (UI: {paths.TEMPORAL_UI})")
    else:
        print(f"using the Gardener Temporal server already running on localhost:{TEMPORAL_PORT}")
    print("worker running; leave this open. Ctrl-C to stop.")
    try:
        asyncio.run(worker.main())
    except KeyboardInterrupt:
        pass
    finally:
        if temporal:
            temporal.terminate()
    return 0


def _ago(seconds: float) -> str:
    s = int(seconds)
    return f"{s}s ago" if s < 90 else f"{s // 60}m ago" if s < 5400 else f"{s // 3600}h ago" if s < 172800 else f"{s // 86400}d ago"


def schedules_line(states: dict[str, bool]) -> str:
    on = sorted(n.removeprefix("gardener-") for n, paused in states.items() if not paused)
    off = sorted(n.removeprefix("gardener-") for n, paused in states.items() if paused)
    return "none installed (`gardener schedule install`)" if not states else f"on: {', '.join(on) or 'none'}; paused: {', '.join(off) or 'none'}"


def last_run_line(wf, now: float) -> str:
    if wf is None:
        return "no planning run yet (`gardener run tags`)"
    when = wf.start_time.timestamp() if getattr(wf, "start_time", None) else now
    return f"{wf.id[:40]} {_ago(now - when)} ({wf.status.name.lower() if wf.status else '?'})"


async def status(argv: list[str]) -> int:
    """One screen: is it running, what happened last, what was changed, did anything go wrong."""
    import time
    from temporalio.client import Client
    from . import preflight, schedule
    from .decisions import DecisionStore, summary_text
    from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE
    addr = temporal_address()
    try:
        client = await asyncio.wait_for(Client.connect(addr), 5)
    except Exception:  # noqa: BLE001
        print(f"Temporal:   not reachable at {addr}. Start it with `gardener up`.")
        return 1
    now = time.time()
    checks = await preflight.check_temporal(addr, [SLOW_QUEUE, WRITE_QUEUE, LLM_QUEUE], client=client)
    workers = [c for c in checks if c.name.startswith("worker:")]
    print(f"Temporal:   up at {addr}; worker " + (", ".join(f"{c.name.split('-')[-1]} {'ok' if c.level == preflight.OK else 'MISSING'}" for c in workers)))
    if any(c.level != preflight.OK for c in workers):
        print("            no worker is polling: run `gardener up` (or start the service)")
    print(f"Schedules:  {schedules_line(await schedule.schedule_states(client))}")
    last = None
    async for wf in client.list_workflows('WorkflowType="ReorgPlanWorkflow"', limit=1):
        last = wf
    print(f"Last run:   {last_run_line(last, now)}")
    try:
        store = DecisionStore(paths.STATE)
        text, events = summary_text(store.summary(now - 7 * 86400), 7), store.events(now - 7 * 86400)
        store.close()
    except Exception:  # noqa: BLE001
        text, events = "", []
    print(f"Changes:    {text or 'nothing recorded in the last 7 days'}")
    if events:
        latest, times = {}, {}
        for ts, what in events:   # newest first: the same problem on every run is one line, not a screenful
            latest.setdefault(what, ts)
            times[what] = times.get(what, 0) + 1
        print(f"Problems:   {len(latest)} in the last 7 days")
        for what, ts in list(latest.items())[:5]:
            print(f"            {_ago(now - ts)}{f' ({times[what]} times)' if times[what] > 1 else ''}: {what}")
    return 0


def demo(argv: list[str]) -> int:
    from . import demo as d
    return asyncio.run(d.main(argv))


COMMANDS = {"init": init, "doctor": doctor, "status": lambda argv: asyncio.run(status(argv)), "up": up, "demo": demo, "run": _forward("run"), "history": _forward("history"),
            "undo": _forward("undo"), "schedule": _forward("schedule"), "service": _forward("service"), "watch": _forward("watch"),
            "query": _forward("query"),
            "setup": _forward("wizard"), "uninstall": lambda argv: _forward("wizard")(["uninstall", *argv]),
            "plugin": lambda argv: _forward("wizard")(["plugin", *argv]),
            "worker": lambda argv: asyncio.run(__import__("gardener.worker", fromlist=["main"]).main()) or 0}


def _plugin_commands() -> dict:
    """Commands of every installed plugin, turned on or not (`gardener wispr login` is how one is turned on), and `import`
    once a source is turned on."""
    found: dict = {}
    for entry in plugins.installed().values():
        try:
            found |= {name: (lambda argv, fn=fn: _call(fn, argv)) for name, fn in entry.load().commands.items()}
        except Exception:  # `doctor` reports a plugin that cannot be loaded
            continue
    if any(p.sources for p in plugins.load()):
        from .import_cli import main as import_main
        found["import"] = import_main
    return found


def _help() -> str:
    lines = []
    for entry in plugins.installed().values():
        try:
            lines.append(f"  gardener {entry.name:<39}{entry.load().help}")
        except Exception:  # noqa: BLE001
            continue
    return "\n".join([__doc__.strip(), *(["plugins:", *lines] if lines else [])])


def _run(command: str, argv: list[str], run=None) -> int:
    """Run a subcommand; a Temporal server that is not there is an ordinary situation, not a traceback."""
    sys.argv[0] = f"gardener {command}"   # what argparse shows in usage and errors
    try:
        return (run or COMMANDS[command])(argv)
    except RuntimeError as e:
        if "Failed client connect" not in str(e):
            raise
        print(f"Temporal is not reachable at {temporal_address()}. Start it with `gardener up`.", file=sys.stderr)
        return 1


def version() -> str:
    from importlib import metadata   # pyproject.toml is the single source of the version; this reads what was installed from it
    try:
        return metadata.version("obsidian-gardener")
    except metadata.PackageNotFoundError:
        return "unknown (reinstall with `pip install -e .`)"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("--version", "-V"):
        print(f"gardener {version()}")
        return 0
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_help())
        return 0
    if argv[0] in COMMANDS:
        return _run(argv[0], argv[1:])
    extra = _plugin_commands()          # a core command can never be replaced by a plugin
    if argv[0] in extra:
        return _run(argv[0], argv[1:], extra[argv[0]])
    if argv[0] == "ui":
        print("The web UI is an optional plugin: `gardener plugin add ui`", file=sys.stderr)
    else:
        print(_help())
    return 2


if __name__ == "__main__":
    sys.exit(main())
