"""gardener setup                 guided set-up: asks about each choice, signs you in, starts everything; safe to run again
gardener uninstall             guided removal: shows what it found and asks first; your vault is never deleted
gardener plugin list | add NAME | remove NAME      optional features: ui, wispr

Every question shows its default in capitals or brackets; Enter takes it."""
from __future__ import annotations
import argparse, asyncio, getpass, json, os, shutil, socket, sqlite3, subprocess, sys, time
from datetime import datetime
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import paths, plugins, preflight, schedule, service
from .llm import DEFAULT_MODEL
from .privacy import find_entry
from .rawio import write_atomic
from .snapshot import vault_lock

TEMPORAL_UI = "http://localhost:8233"
EMBED_MODEL = "nomic-embed-text"
OPTIONAL = {"ui": "a web page to search your notes and watch the jobs", "wispr": "import your Wispr Flow meetings"}
SECRETS = ("anthropic_api_key", "wispr_token.json")
JOBS = {"gardener-frontmatter": "add missing frontmatter (daily)", "gardener-tags": "tag untagged notes (daily)",
        "gardener-reorg": "file loose notes into folders, using Folder Rules.md (daily)",
        "gardener-links": "add links between related notes (weekly, Claude)",
        "gardener-propagate": "carry updates from new notes to the notes they concern (every 30 min, Claude)"}


class Stop(Exception):
    """The person said no, or a step that everything else needs failed."""


class Ask:
    def __init__(self, assume: bool = False):
        self.assume = assume

    def _read(self, prompt: str) -> str:
        try:
            return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise Stop("stopped; run the same command again to carry on") from None

    def text(self, question: str, default: str = "") -> str:
        if self.assume:
            return default
        return self._read(f"{question}{f' [{default}]' if default else ''}: ") or default

    def yes(self, question: str, default: bool = True) -> bool:
        if self.assume:
            return default
        while True:
            a = self._read(f"{question} [{'Y/n' if default else 'y/N'}]: ").lower()
            if not a:
                return default
            if a in ("y", "yes", "n", "no"):
                return a[0] == "y"

    def pick(self, question: str, items: list[str], chosen: list[int]) -> list[int]:
        """Numbers from a printed list: "1,3", "all" or "none". Returns indexes."""
        if self.assume:
            return chosen
        shown = ",".join(str(i + 1) for i in chosen) or "none"
        for i, item in enumerate(items):
            print(f"  {i + 1}. {item}")
        while True:
            a = self.text(question, shown).lower().replace(" ", "")
            if a in ("none", "all"):
                return [] if a == "none" else list(range(len(items)))
            parts = a.split(",")
            if all(p.isdigit() and 0 < int(p) <= len(items) for p in parts):
                return sorted({int(p) - 1 for p in parts})
            print(f"  numbers from 1 to {len(items)}, separated by commas; or all, or none")


def _run(cmd: list[str], quiet: bool = False) -> bool:
    if not quiet:
        print("  + " + " ".join(cmd))
    try:
        return subprocess.run(cmd, capture_output=quiet).returncode == 0
    except OSError as e:
        print(f"  could not run {cmd[0]}: {e}")
        return False


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _wait(port: int, seconds: int = 30) -> bool:
    for _ in range(seconds * 2):
        if _listening(port):
            return True
        time.sleep(0.5)
    return False


def _title(n: int, of: int, text: str) -> None:
    print(f"\n[{n}/{of}] {text}")


def _config() -> dict:
    f = paths.home() / "config.json"
    return json.loads(f.read_text()) if f.exists() else {}


def _save(conf: dict) -> None:
    paths.secure_home(create=True)
    write_atomic(paths.home() / "config.json", (json.dumps(conf, indent=2) + "\n").encode())


# ---------------------------------------------------------------- plugins

def plugin_source(name: str) -> str | None:
    """Where to install an optional plugin from: the same place this Gardener came from."""
    try:
        text = metadata.distribution("obsidian-gardener").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if not text:
        return None
    info = json.loads(text)
    url = info.get("url", "")
    if url.startswith("file:"):
        folder = Path(unquote(urlparse(url).path)) / "plugins" / name
        return str(folder) if (folder / "pyproject.toml").is_file() else None
    if vcs := info.get("vcs_info"):
        ref = vcs.get("requested_revision") or vcs.get("commit_id")
        return f"{vcs['vcs']}+{url}@{ref}#subdirectory=plugins/{name}"
    return None


def _in_pipx() -> bool:
    return (Path(sys.prefix) / "pipx_metadata.json").is_file() and bool(shutil.which("pipx"))


def add_plugin(name: str) -> bool:
    if name not in plugins.installed():
        source = plugin_source(name)
        if not source:
            print(f"  cannot tell where to get the {name} plugin: from a clone of the repository, run `pip install plugins/{name}` "
                  "in the environment Gardener is installed in")
            return False
        cmd = ["pipx", "inject", "--force", Path(sys.prefix).name, source] if _in_pipx() else [sys.executable, "-m", "pip", "install", source]
        if not _run(cmd):
            return False
    if name == "ui":   # nothing to sign in to: installing it is choosing it. wispr is turned on by its sign-in
        plugins.set_enabled(name, True)
    return True


def remove_plugin(name: str) -> None:
    if name == "wispr" and name in plugins.installed():
        _run([sys.executable, "-m", "gardener.cli", "wispr", "logout"])
    if name == "ui" and sys.platform == "darwin":
        service.uninstall(["ui"])
    plugins.set_enabled(name, False)
    if name in plugins.installed():
        _run(["pipx", "uninject", Path(sys.prefix).name, f"gardener-{name}"] if _in_pipx()
             else [sys.executable, "-m", "pip", "uninstall", "-y", f"gardener-{name}"])


def plugin_command(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener plugin", description="Optional features.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for c in ("add", "remove"):
        sub.add_parser(c).add_argument("name", choices=sorted(OPTIONAL))
    a = ap.parse_args(argv)
    if a.cmd == "list":
        have, on = plugins.installed(), plugins.configured()
        for name, what in OPTIONAL.items():
            print(f"{name:8} {'on' if name in on else 'installed' if name in have else 'not installed':14} {what}")
        return 0
    if a.cmd == "remove":
        remove_plugin(a.name)
        return 0
    if not add_plugin(a.name):
        return 1
    print(f"{a.name} added. " + ("Next: `gardener wispr login`" if a.name == "wispr" else "Start it with `gardener setup`, or `gardener ui`."))
    return 0


# ---------------------------------------------------------------- setup

def known_vaults() -> list[str]:
    """The vaults Obsidian has opened on this computer, so nobody has to type a path."""
    places = [Path.home() / "Library/Application Support/obsidian", Path.home() / ".config/obsidian"]
    for folder in places:
        try:
            vaults = json.loads((folder / "obsidian.json").read_text())["vaults"].values()
            return sorted(v["path"] for v in vaults if Path(v["path"]).is_dir())
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
    return []


def _vault(ask: Ask) -> Path:
    found = known_vaults()
    default = _config().get("vault") or (found[0] if found else "")
    if len(found) > 1:
        print("Obsidian knows these vaults:")
        for i, v in enumerate(found):
            print(f"  {i + 1}. {v}")
    while True:
        answer = ask.text("Which vault? (a number or a folder)" if len(found) > 1 else "Where is your Obsidian vault?", default)
        if answer.isdigit() and 0 < int(answer) <= len(found):
            answer = found[int(answer) - 1]
        vault = Path(answer).expanduser().resolve() if answer else None
        if vault and vault.is_dir():
            return vault
        print("  that is not a folder")


def _private(ask: Ask, vault: Path, conf: dict) -> None:
    print("Notes in a private folder are never sent to Claude and never changed.")
    folders = sorted(p.name for p in vault.iterdir() if p.is_dir() and not p.name.startswith("."))
    current = conf.get("no_llm_folders", [])
    chosen = {find_entry(str(vault), e) for e in current}
    nested = [e for e in current if find_entry(str(vault), e) not in folders]   # deeper paths, or gone: kept as they are
    picked = ask.pick("Which folders are private?", folders, [i for i, f in enumerate(folders) if f in chosen]) if folders else []
    conf["no_llm_folders"] = sorted({*(folders[i] for i in picked), *nested})
    print(f"  private: {', '.join(conf['no_llm_folders']) or 'none'}")


def _rules(ask: Ask, vault: Path) -> None:
    if (vault / "Folder Rules.md").exists():
        print("Folder Rules.md is there: filing loose notes will use it.")
    elif ask.yes("Create Folder Rules.md from your folders? Filing loose notes needs it (it is a note you can edit)", False):
        from .cli import _rules_suggestion
        (vault / "Folder Rules.md").write_text("# Folder Rules\n\n" + _rules_suggestion(vault))
        print("  created: edit it to the folders loose notes may be moved into")


def _claude(ask: Ask) -> bool:
    print("Claude finds links and carries updates between notes, and files imported meetings. Excerpts of notes outside your\n"
          "private folders are sent to the Anthropic API, billed to your Claude Console account. Everything else works without it.")
    check = preflight.check_anthropic(DEFAULT_MODEL)
    if check.level == preflight.OK:
        print(f"  already signed in ({check.detail})")
        return True
    if ask.assume:
        print("  not signed in; run `gardener setup` without --yes, or `ant auth login`")
        return False
    print("  1. sign in through your browser (no key to copy)\n  2. paste an API key\n  3. skip for now")
    choice = ask.text("How?", "1")
    if choice == "1":
        if not shutil.which("ant"):
            if not (shutil.which("brew") and ask.yes("The sign-in tool `ant` is missing. Install it with Homebrew?")
                    and _run(["brew", "install", "anthropics/tap/ant"])):
                print("  install it (https://platform.claude.com/docs/en/cli-sdks-libraries/cli), then run setup again")
                return False
        _run(["ant", "auth", "login"])
    elif choice == "2":
        try:
            key = getpass.getpass("API key (not shown): ").strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            return False
        paths.secure_home(create=True)
        f = paths.home() / "anthropic_api_key"
        write_atomic(f, (key + "\n").encode())
        f.chmod(0o600)
    else:
        return False
    check = preflight.check_anthropic(DEFAULT_MODEL)
    print(f"  {'signed in' if check.level == preflight.OK else 'that did not work: ' + check.detail}")
    return check.level == preflight.OK


def _search(ask: Ask) -> None:
    """Ollama and its embedding model are required: search by meaning and similar-note evidence come from them."""
    print(f"Gardener reads your notes with Ollama ({EMBED_MODEL}), on this computer. It is required.")
    if preflight.check_ollama("http://localhost:11434", EMBED_MODEL).level != preflight.OK:
        if not shutil.which("ollama") and not (shutil.which("brew") and ask.yes("Ollama is missing. Install it with Homebrew?")
                                               and _run(["brew", "install", "ollama"])):
            raise Stop("install Ollama (https://ollama.com), then run setup again")
        if not _listening(11434):
            if sys.platform != "darwin":
                raise Stop("start Ollama (`ollama serve`), then run setup again")
            if service.install(["ollama"], paths.home()) or not _wait(11434):
                raise Stop(f"Ollama did not start; see {paths.home() / 'logs' / 'ollama.log'}")
        print("  getting the model (about 300 MB)")
        if not _run(["ollama", "pull", EMBED_MODEL]):
            raise Stop(f"the model did not download; check your connection and run setup again (or `ollama pull {EMBED_MODEL}`)")
    print("  ready")
    if sys.platform == "darwin" and _listening(11434) and "ollama" not in service.managed():
        print("  note: an Ollama you started yourself is serving. So that it is back after a restart, set the app to open at login,\n"
              "  or quit it and run `gardener service install --only ollama`.")


def _services(ask: Ask, vault: Path, ui: bool) -> None:
    if sys.platform != "darwin":
        print("Background services are macOS only. Run `gardener up` under your own service manager, then run setup again\n"
              "to install the schedules.")
        return
    wanted = ["worker", *(["ui"] if ui else [])]
    extras = {"watcher": ("File a loose note soon after it arrives, instead of once a day?", True),
              "keepawake": ("Keep the Mac awake while plugged in, so scheduled jobs run?", False)}
    for name, (question, default) in extras.items():
        if ask.yes(question, name in service.managed() or (default and not ask.assume)):
            wanted.append(name)
        elif name in service.managed():
            service.uninstall([name])
    if "ui" in service.managed() and not ui:
        service.uninstall(["ui"])
    if "temporal" in service.managed() or not _listening(7233):
        wanted.insert(0, "temporal")
    else:
        print("  using the Temporal server already running on localhost:7233")
    if not shutil.which("temporal"):
        raise Stop("the Temporal CLI is missing: `brew install temporal`, then run setup again")
    if service.install(wanted, paths.home(), str(vault)):
        raise Stop("the services did not start; fix what is named above and run setup again")
    if not _wait(7233):
        raise Stop(f"Temporal did not start; see {paths.home() / 'logs' / 'temporal.log'}")


async def _apply_jobs(vault: str, names: list[str], on: list[str]) -> None:
    await schedule.install(vault, paths.HOME)
    if on:
        await schedule.set_paused(on, False)
    if off := [n for n in names if n not in on]:
        await schedule.set_paused(off, True)


def _jobs(ask: Ask, vault: Path, claude: bool) -> None:
    conf = _config()
    if ask.yes("Apply changes automatically? Each batch is snapshotted and `gardener undo` reverses it. No = only plan and log",
               conf.get("automation") != "off"):
        conf.pop("automation", None)
    else:
        conf["automation"] = "off"
    _save(conf)
    if not _listening(7233):
        print("  Temporal is not running, so no jobs are scheduled yet")
        return
    names = [n for n, (_, _, llm) in schedule.PLANS.items() if claude or not llm]
    if not claude:
        print("  links and propagate stay off: they need Claude")
    default = [i for i, n in enumerate(names) if n != "gardener-reorg" or (vault / "Folder Rules.md").exists()]
    on = [names[i] for i in ask.pick("Which jobs should run?", [JOBS.get(n, n) for n in names], default)]
    try:
        asyncio.run(_apply_jobs(str(vault), list(schedule.PLANS), on))
    except RuntimeError as e:
        print(f"  could not schedule ({e}); run setup again once Temporal is up")


def _wispr(ask: Ask) -> None:
    print("Signing in imports meetings as notes; their titles, attendees and summaries go to Claude to pick a folder.")
    if not ask.yes("Sign in to Wispr Flow now (opens your browser)?"):
        print("  later: `gardener wispr login`")
        return
    _run([sys.executable, "-m", "gardener.cli", "wispr", "login"])


def setup(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="gardener setup", description="Set Gardener up, step by step. Safe to run again.").parse_args(argv)
    ask = Ask()
    if not sys.stdin.isatty():
        print("`gardener setup` asks questions: run it in a terminal", file=sys.stderr)
        return 2
    try:
        print("Gardener setup. Nothing in your notes changes until the jobs run, and every change can be undone.")
        print("\nYour vault (the only thing required)")
        vault = _vault(ask)
        conf = _config()
        conf["vault"] = str(vault)
        _private(ask, vault, conf)
        _save(conf)   # before anything can reach Claude
        print("\nSearch model (required)")
        _search(ask)
        full = ask.yes("\nSet up the optional parts now (Claude, web page, meeting import)? "
                                                    "No = start with the basics; run setup again any time")
        steps = iter(range(1, 7))
        of = 6 if full else 2
        on = plugins.configured()
        claude, ui, wispr = preflight.check_anthropic(DEFAULT_MODEL).level == preflight.OK, "ui" in on, False
        if full:
            _rules(ask, vault)
            _title(next(steps), of, "Claude (optional)")
            claude = _claude(ask)
            _title(next(steps), of, "Optional features")
            ui = bool(ask.yes("Web page to search your notes and watch the jobs?", True) and add_plugin("ui"))
            if not ui and "ui" in on:
                remove_plugin("ui")
            wispr = bool(ask.yes("Import meetings from Wispr Flow?", "wispr" in on) and add_plugin("wispr"))
            if not wispr and "wispr" in on:
                remove_plugin("wispr")

        _title(next(steps), of, "Background services")
        _services(ask if full else Ask(True), vault, ui)

        _title(next(steps), of, "Jobs")
        _jobs(ask, vault, claude)

        if full:
            _title(next(steps), of, "Sign in to your sources")
            if wispr:
                _wispr(ask)
            else:
                print("nothing to sign in to")
            _title(next(steps), of, "Check")
        time.sleep(3 if _listening(7233) else 0)   # give a new worker a moment to poll
        from .cli import doctor
        ready = doctor([]) == 0
    except Stop as e:
        print(f"\n{e}", file=sys.stderr)
        return 1
    print(f"\nTemporal UI (workflows and schedules): {TEMPORAL_UI}")
    if ui:
        print("Gardener UI (search and activity):     http://127.0.0.1:8765")
    print("What changed: `gardener history log`   Undo: `gardener undo --list`   Remove: `gardener uninstall`")
    return 0 if ready else 1


# ---------------------------------------------------------------- uninstall

def imported_notes(home: Path, vault: str) -> list[Path]:
    if not vault or not (home / "state.db").exists():
        return []
    db = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)
    try:
        rows = db.execute("select path from imports").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        db.close()
    return [Path(vault) / p for (p,) in rows if (Path(vault) / p).is_file()]


async def _drop_schedules() -> None:
    client = await schedule._client()
    for name in await schedule.schedule_states(client):
        await client.get_schedule_handle(name).delete()


def uninstall(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="gardener uninstall", description="Remove Gardener, step by step. Your vault is never deleted.").parse_args(argv)
    ask = Ask()
    if not sys.stdin.isatty():
        print("`gardener uninstall` asks questions: run it in a terminal", file=sys.stderr)
        return 2
    home, vault = paths.home(), paths.vault_default() or ""
    services = service.managed() if sys.platform == "darwin" else []
    notes = imported_notes(home, vault)
    print(f"Found:\n  services:       {', '.join(services) or 'none'}\n  data folder:    {home if home.exists() else 'none'}"
          f"\n  imported notes: {len(notes)}\n  plugins:        {', '.join(sorted(plugins.installed())) or 'none'}"
          f"\n  your vault:     {vault or 'not set'} (stays)")
    try:
        if not ask.yes("\nStop Gardener and remove its services and schedules?", True):
            return 1
        delete = bool(home.exists()) and not ask.yes("Keep a backup of your settings, history and undo snapshots? (sign-ins are deleted "
                                                     "either way)", True)
        if delete and ask.text("Without a backup you cannot undo past changes. Type delete to confirm") != "delete":
            raise Stop("nothing was changed")
        move_notes = bool(notes) and ask.yes(f"Also move the {len(notes)} imported meeting note(s) out of your vault?", False)
        program = _in_pipx() and ask.yes("Uninstall the gardener program too?", True)
    except Stop as e:
        print(f"\n{e}", file=sys.stderr)
        return 1

    backup = Path.home() / "gardener-backups" / datetime.now().strftime("%Y%m%d-%H%M%S")
    if _listening(7233):
        try:
            asyncio.run(_drop_schedules())
            print("schedules removed")
        except Exception as e:  # noqa: BLE001 - the server's data goes with the data folder anyway
            print(f"could not remove the schedules ({type(e).__name__}); remove any `gardener-*` ones in {TEMPORAL_UI}")
    with vault_lock(str(home / "snapshots.git"), lambda: None) if home.exists() else open(os.devnull):
        if services:
            service.uninstall(services)   # holding the lock: nothing is half-way through writing a note
    if move_notes:
        for note in notes:
            to = backup / "notes" / note.relative_to(vault)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(note, to)
        print(f"moved {len(notes)} imported note(s) to {backup / 'notes'}")
    if home.exists():
        for name in SECRETS:
            (home / name).unlink(missing_ok=True)
        if delete:
            shutil.rmtree(home)
            print(f"deleted {home}")
        else:
            backup.mkdir(parents=True, exist_ok=True)
            backup.parent.chmod(0o700)
            shutil.move(home, backup / "gardener-home")
            print(f"moved {home} to {backup / 'gardener-home'}")
    print("\nStill on this computer, because other things may use them:\n  Temporal CLI, pipx:  brew uninstall temporal pipx"
          f"\n  Search model:        ollama rm {EMBED_MODEL}\n  Claude sign-in:      ant auth logout")
    if program:
        print("\nUninstalling the program.")
        sys.stdout.flush()
        os.execvp("pipx", ["pipx", "uninstall", Path(sys.prefix).name])   # replaces this process: it removes its own files
    print("The program is still installed: `pipx uninstall obsidian-gardener` removes it." if _in_pipx() else "")
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "uninstall":
        return uninstall(argv[1:])
    if argv and argv[0] == "plugin":
        return plugin_command(argv[1:])
    return setup(argv)
