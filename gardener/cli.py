"""gardener: one command for everything. Each subcommand forwards to the module that does the work.

  gardener init --vault ~/Vault [--private Taxes ...]   write ~/.gardener/config.json (nothing in the vault is touched)
  gardener doctor                                        check what is installed and running, in plain words
  gardener up                                            run Temporal (dev server) and the worker in this terminal
  gardener run tags|frontmatter|reorg|links|propagate    plan changes; approved ones are applied (add --preview to plan only)
  gardener approve list|show|...                         review and decide proposals (see `gardener approve`)
  gardener demo                                          try everything on a throwaway sample vault; touches nothing of yours
  gardener undo --list | <sha> [--apply]                 reverse an applied batch
  gardener schedule | service | slack | watch | worker   unattended running, Slack approvals, the file watcher
"""
from __future__ import annotations
import argparse, asyncio, inspect, json, os, shutil, socket, subprocess, sys, time
from pathlib import Path
from . import paths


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
    ap.add_argument("--private", action="append", default=[], metavar="FOLDER", help="a top-level folder that must never be sent to an API, shown in Slack or changed (repeatable)")
    ap.add_argument("--create-rules", action="store_true", help="create Folder Rules.md in the vault from its folders (the only thing init can write there)")
    a = ap.parse_args(argv)
    vault = Path(a.vault).expanduser().resolve()
    if not vault.is_dir():
        print(f"{vault} is not a folder", file=sys.stderr)
        return 1
    home = paths.home()
    home.mkdir(parents=True, exist_ok=True)
    f = home / "config.json"
    conf = json.loads(f.read_text()) if f.exists() else {}
    conf["vault"] = str(vault)
    conf["no_llm_folders"] = sorted({*conf.get("no_llm_folders", []), *a.private})
    f.write_text(json.dumps(conf, indent=2) + "\n")
    print(f"wrote {f}\n  vault: {vault}\n  private folders (never sent to an API or shown in Slack): {conf['no_llm_folders'] or 'none yet'}")
    if not conf["no_llm_folders"]:
        print("  tip: list sensitive folders now with `gardener init --private Taxes --private Medical`, before enabling Slack or an API key")
    rules = vault / "Folder Rules.md"
    if rules.exists():
        print("  Folder Rules.md exists: reorg will use it")
    elif a.create_rules:
        rules.write_text("# Folder Rules\n\n" + _rules_suggestion(vault))
        print("  created Folder Rules.md: edit it to the folders loose notes may be moved into")
    else:
        print("  reorg (moving loose notes) needs a Folder Rules.md; to create one from your folders: `gardener init --create-rules`")
    print("\nnext: `gardener up` in one terminal, then `gardener run tags` in another, then `gardener approve list`.\n"
          "Not ready to commit to a service? `gardener demo` shows the whole flow on a sample vault first.")
    return 0


def doctor(argv: list[str]) -> int:
    from . import preflight
    extra = list(argv)
    if "--vault" not in extra and paths.vault_default():
        extra = ["--vault", paths.vault_default(), *extra]
    return preflight.main(["--sqlite-path", f"{paths.HOME}/index.db", "--write", *extra])


def _port_open(port: int = 7233) -> bool:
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
        temporal = subprocess.Popen([exe, "server", "start-dev", "--db-filename", str(paths.home() / "temporal.db")],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if _port_open():
                break
            time.sleep(0.5)
        else:
            temporal.terminate()
            print("Temporal did not start within 30 seconds", file=sys.stderr)
            return 1
        print("started Temporal (UI: http://localhost:8233)")
    else:
        print("using the Temporal server already running on localhost:7233")
    print("worker running; leave this open. Ctrl-C to stop.")
    try:
        asyncio.run(worker.main())
    except KeyboardInterrupt:
        pass
    finally:
        if temporal:
            temporal.terminate()
    return 0


def demo(argv: list[str]) -> int:
    from . import demo as d
    return asyncio.run(d.main(argv))


COMMANDS = {"init": init, "doctor": doctor, "up": up, "demo": demo, "run": _forward("run"), "approve": _forward("approve"),
            "undo": _forward("undo"), "schedule": _forward("schedule"), "service": _forward("service"), "watch": _forward("watch"),
            "query": _forward("query"), "slack": lambda argv: asyncio.run(__import__("gardener.slack_bot", fromlist=["main"]).main()),
            "worker": lambda argv: asyncio.run(__import__("gardener.worker", fromlist=["main"]).main()) or 0}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help") or argv[0] not in COMMANDS:
        print(__doc__.strip())
        return 0 if not argv or argv[0] in ("-h", "--help", "help") else 2
    return COMMANDS[argv[0]](argv[1:])


if __name__ == "__main__":
    sys.exit(main())
