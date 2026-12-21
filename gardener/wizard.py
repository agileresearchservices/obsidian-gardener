"""gardener setup        guided set-up: asks about each choice, signs you in, starts everything. Run it again to change something
gardener uninstall    guided removal: shows what it found and asks first. Your vault and notes stay

Every question shows its default in capitals or brackets, and Enter takes it. On a later run, Enter changes nothing."""
from __future__ import annotations
import argparse, asyncio, contextlib, getpass, io, json, os, shutil, socket, sqlite3, subprocess, sys, time
from datetime import datetime
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import paths, plugins, preflight, record, schedule, service
from .llm import DEFAULT_MODEL
from .models import DriftConfig
from .rawio import write_atomic
from .settings import calendar_allowed, claude_allowed, web_allowed
from .snapshot import vault_lock

EMBED_MODEL = "nomic-embed-text"
OLLAMA_URL, OLLAMA_PORT = "http://localhost:11434", 11434
UI_ADDRESS = "http://127.0.0.1:8765"
SECRETS = ("anthropic_api_key", "wispr_token.json")     # deleted by uninstall, never backed up
# The optional plugins in plugins/ (a test keeps the two equal): what each is for, its sign-in and sign-out, and its services.
CATALOGUE = {
    "ui": {"name": "the Gardener page", "what": "to search your notes, chat with Claude about them (it proposes, you approve) and see what Gardener is doing, in your browser",
           "services": ["ui"]},
    "wispr": {"name": "Wispr Flow", "what": "to turn your meetings into notes (with Claude on, their titles, attendees and summaries "
              "go to Claude to choose a folder)", "login": ["wispr", "login"], "logout": ["wispr", "logout"], "services": []},
    "speech": {"name": "spoken replies", "what": "to read the chat's replies aloud in a natural local voice (Kokoro; needs `uv`, downloads a 350 MB model once, "
               "nothing leaves this computer)", "services": ["speech"], "default": False},   # a big download: never on by default
    "mcp": {"name": "search for Claude agents", "what": "so Claude agents and apps can search and read your notes (read-only; `gardener mcp` is "
            "the command to register with them)", "services": []},
}
JOBS = {"gardener-frontmatter": "add missing properties to notes (daily)", "gardener-tags": "tag notes that have few tags (daily)",
        "gardener-reorg": "move loose notes into your folders (daily)",
        "gardener-links": "link related notes (weekly, uses Claude)",
        "gardener-propagate": "add updates from new notes to older ones (every 30 minutes, uses Claude)"}
EXTRAS = {"watcher": ("tidy new notes at once", "Tidy a new note within minutes of saving it, not just once a day?", True),   # name, question,
          "keepawake": ("keep the Mac awake", "Stop your Mac sleeping while it is plugged in, so jobs run on time?", True)}  # first-run default
def _extras() -> dict:
    """The optional services this computer can run (keeping a Mac awake means nothing on Linux)."""
    return {n: v for n, v in EXTRAS.items() if n != "keepawake" or sys.platform == "darwin"}


BREW = {"temporal": "the Temporal CLI", "ollama": "Ollama", "anthropics/tap/ant": "the Claude sign-in tool `ant`"}
CLAUDE_TEXT = ("Claude is Anthropic's AI. Gardener uses it to link related notes, to add updates from new notes to older ones, and to\n"
               "file your meetings. This means any note in your vault may be sent to Anthropic, and you pay for what is used.\n"
               "Claude is on unless you say no here. Without it, everything else still works.")


class Stop(Exception):
    """A step that everything else needs failed, or the person said no."""


class Left(Stop):
    """The person left part-way (Ctrl-C, or the end of the input)."""


class Ask:
    def _read(self, prompt: str) -> str:
        try:
            return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise Left("Stopped. Run the same command again to carry on.") from None

    def text(self, question: str, default: str = "") -> str:
        return self._read(f"{question}{f' [{default}]' if default else ''}: ") or default

    def yes(self, question: str, default: bool = True) -> bool:
        while True:
            a = self._read(f"{question} [{'Y/n' if default else 'y/N'}]: ").lower()
            if not a:
                return default
            if a in ("y", "yes", "n", "no"):
                return a[0] == "y"

    def pick(self, question: str, items: list[str], chosen: list[int]) -> list[int]:
        """Numbers from a printed list: "1,3", "all" or "none". Returns indexes; Enter keeps `chosen`."""
        for i, item in enumerate(items):
            print(f"  {i + 1}. {item}")
        while True:
            a = ",".join(self.text(question, ",".join(str(i + 1) for i in chosen) or "none").lower().replace(",", " ").split())
            if a in ("none", "all"):
                return [] if a == "none" else list(range(len(items)))
            parts = [p for p in a.split(",") if p]
            if parts and all(p.isdigit() and 0 < int(p) <= len(items) for p in parts):
                return sorted({int(p) - 1 for p in parts})
            print(f"  type numbers from 1 to {len(items)} (for example: 1 3), or all, or none")


def _run(cmd: list[str], quiet: bool = False, env: dict | None = None, doing: str = "") -> bool:
    """Run a command. `doing`: say that instead of showing the command, and show its output only if it fails."""
    if doing:
        print(f"  {doing}...", flush=True)
    elif not quiet:
        print("  + " + " ".join(cmd))
    try:
        done = subprocess.run(cmd, capture_output=quiet or bool(doing), env={**os.environ, **env} if env else None)
    except OSError as e:
        print(f"  could not run {cmd[0]}: {e}")
        return False
    if done.returncode and doing:
        print((getattr(done, "stderr", None) or getattr(done, "stdout", None) or b"").decode(errors="replace")[-2000:])
    return done.returncode == 0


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


def _temporal_up() -> bool:
    """Whether Gardener's Temporal server (or the one TEMPORAL_ADDRESS names) answers."""
    host, _, port = paths.temporal_address().rpartition(":")
    try:
        with socket.create_connection((host or "localhost", int(port)), timeout=0.5):
            return True
    except (OSError, ValueError):
        return False


def _async(make, what: str):
    try:
        return asyncio.run(make())
    except Exception as e:  # noqa: BLE001 - said in words; running setup again carries on
        print(f"  could not {what} ({type(e).__name__}: {e}); run setup again once Temporal is up")
        return None


async def _states_now() -> dict[str, bool]:
    return await schedule.schedule_states(await schedule._client())


def _states() -> dict[str, bool] | None:
    """{schedule: paused} for Gardener's schedules, or None when Temporal is not running."""
    return _async(_states_now, "read the jobs") if _temporal_up() else None


def _title(n: int, of: int, text: str) -> None:
    print(f"\n[{n}/{of}] {text}")


def _config() -> dict:
    f = paths.home() / "config.json"
    try:
        return json.loads(f.read_text()) if f.exists() else {}
    except ValueError:
        raise Stop(f"{f} is not valid JSON: fix it, then run setup again") from None


def _update(**values) -> None:
    """Set these settings and keep every other one. config.json is not rewritten when nothing changes."""
    conf = _config()
    if {**conf, **values} == conf:
        return
    paths.secure_home(create=True)
    write_atomic(paths.home() / "config.json", (json.dumps({**conf, **values}, indent=2) + "\n").encode())


def _brew(formula: str) -> bool:
    """Install a Homebrew formula and record it, so that uninstall can offer to remove it. One already there is never recorded."""
    if _run(["brew", "list", "--formula", formula], quiet=True):
        print(f"  {formula} is installed with Homebrew but not on your PATH: `brew link {formula}`, then run setup again")
        return False
    if not _run(["brew", "install", formula]):
        return False
    record.add("brew", formula)
    return True


# ---------------------------------------------------------------- plugins

def plugin_source(name: str) -> str | None:
    """Where to install a plugin from: the same place, and the same commit, this Gardener came from."""
    try:
        text = metadata.distribution("obsidian-gardener").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if not text:
        return None
    info = json.loads(text)
    url = info.get("url", "")
    if vcs := info.get("vcs_info"):
        ref = vcs.get("commit_id") or vcs.get("requested_revision")
        return f"{vcs['vcs']}+{url}" + (f"@{ref}" if ref else "") + f"#subdirectory=plugins/{name}"
    if url.startswith("file:"):
        folder = Path(unquote(urlparse(url).path)) / "plugins" / name
        return str(folder) if (folder / "pyproject.toml").is_file() else None
    return None


def _installer() -> str | None:
    """pipx for a pipx install (its environments may have no pip of their own), else pip; None if pipx is needed but missing."""
    if (Path(sys.prefix) / "pipx_metadata.json").is_file():
        return "pipx" if shutil.which("pipx") else None
    return "pip"


def _plugins_on() -> set[str]:
    return set(plugins.configured()) & set(CATALOGUE)


def _origin(package: str) -> tuple[str, float]:
    """(the commit an installed package came from, or ""; when it was installed, or 0)."""
    try:
        dist = metadata.distribution(package)
    except metadata.PackageNotFoundError:
        return "", 0.0
    try:
        commit = json.loads(dist.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id", "")
    except ValueError:
        commit = ""
    folder = getattr(dist, "_path", None)
    try:
        return commit, (Path(folder) / "METADATA").stat().st_mtime if folder else 0.0
    except OSError:
        return commit, 0.0


def _plugin_stale(name: str) -> bool:
    """Whether an installed plugin is older than the Gardener installed: reinstalling Gardener in place (`pipx install --force`)
    keeps injected plugins at the code they were injected with."""
    core_commit, core_when = _origin("obsidian-gardener")
    commit, when = _origin(f"gardener-{name}")
    if core_commit and commit:
        return commit != core_commit
    return bool(core_when and when and when < core_when)


def add_plugin(name: str, again: bool = False) -> bool:
    """Install a plugin (`again`: over the one there) from where Gardener came from; the web page is turned on as well."""
    if name == "speech" and not shutil.which("uv"):
        print("  spoken replies need `uv` (brew install uv), then run setup again")
        return False
    if again or name not in plugins.installed():
        source, tool = plugin_source(name), _installer()
        if not source or not tool:
            print(f"  cannot install the {name} plugin from here. From a clone of the repository run "
                  f"`pipx inject obsidian-gardener ./plugins/{name}` (or, in a virtual environment, `pip install ./plugins/{name}`), "
                  "then run setup again")
            return False
        if not _run(["pipx", "inject", "--force", Path(sys.prefix).name, source] if tool == "pipx"
                    else [sys.executable, "-m", "pip", "install", *(["--force-reinstall"] if again else []), source],
                    doing=f"installing {CATALOGUE[name]['name']}"):
            print(f"  the {name} plugin did not install (see above)")
            return False
    if name in ("ui", "mcp", "speech") and name not in plugins.configured():   # nothing to sign in to: choosing it turns it on. wispr: its sign-in does
        plugins.set_enabled(name, True)
    return True


def remove_plugin(name: str) -> None:
    info = CATALOGUE[name]
    if info.get("logout") and name in plugins.installed():
        _run([sys.executable, "-m", "gardener.cli", *info["logout"]])
    if service.supported() and (running := [s for s in info["services"] if s in service.managed()]):
        service.uninstall(running, quiet=True)
    if name in plugins.configured():
        plugins.set_enabled(name, False)
    if name in plugins.installed():
        tool = _installer()
        if tool:
            _run(["pipx", "uninject", Path(sys.prefix).name, f"gardener-{name}"] if tool == "pipx"
                 else [sys.executable, "-m", "pip", "uninstall", "-y", f"gardener-{name}"],
                 doing=f"removing {info['name']}")


def _plugin_ok(name: str) -> bool:
    """Turned on, and its own check (a sign-in, say) passes."""
    try:
        p = plugins.installed()[name].load()
        checks = p.checks(str(paths.home())) if p.checks else []
    except Exception:  # noqa: BLE001 - a plugin that cannot be loaded is not OK
        return False
    return name in plugins.configured() and all(c.level == preflight.OK for c in checks)


def _plugins(ask: Ask, first: bool) -> set[str]:
    """One question each: add one that is off (yes on a first run), or remove one that is on. Returns those just added."""
    on, added = _plugins_on(), set()
    for n, info in CATALOGUE.items():
        if n in on:
            if ask.yes(f"You have {info['name']}. Remove it? (signs out and uninstalls it)", False):
                remove_plugin(n)
        elif ask.yes(f"Add {info['name']}, {info['what']}?", first and info.get("default", True)) and add_plugin(n):
            added.add(n)
    return added


def _sign_ins(ask: Ask, added: set[str]) -> None:
    """Only a plugin just added, or one whose check fails, is offered a sign-in: signing in again can repeat work (an import)."""
    offered = False
    print()
    for n in sorted(_plugins_on() | added):
        login = CATALOGUE.get(n, {}).get("login")
        if not login or (n not in added and _plugin_ok(n)):
            continue
        offered = True
        if ask.yes(f"Sign in to {CATALOGUE[n]['name']} now? Your browser will open.", n in added):
            _run([sys.executable, "-m", "gardener.cli", *login])
        else:
            print(f"  later: `gardener {' '.join(login)}`")
    if not offered:
        print("  nothing to sign in to")


# ---------------------------------------------------------------- setup steps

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
    default = found[0] if len(found) == 1 else ""   # with several, the person says which: never guess whose notes change
    if len(found) == 1:
        print("Obsidian has one vault on this computer. Press Enter to use it, or type another folder.")
    elif found:
        print("Obsidian has these vaults on this computer:")
        for i, v in enumerate(found):
            print(f"  {i + 1}. {v}")
    while True:
        answer = ask.text("Vault (a number or a folder)" if len(found) > 1 else "Vault folder", default)
        if answer.isdigit() and 0 < int(answer) <= len(found):
            answer = found[int(answer) - 1]
        vault = Path(answer).expanduser().resolve() if answer else None
        if vault and vault.is_dir():
            return vault
        print("  that is not a folder")


def _cloud_folder(vault: Path) -> bool:
    """Whether the vault is in a folder another program keeps in step with other devices."""
    parts = [p.casefold() for p in vault.parts]
    return (any(p.startswith(("dropbox", "onedrive", "google drive", "iclouddrive")) for p in parts)
            or "mobile documents" in parts or "cloudstorage" in parts
            or any((d / ".stfolder").exists() for d in (vault, *vault.parents)))          # Syncthing


def _obsidian_sync_on(vault: Path) -> bool:
    try:
        on = json.loads((vault / ".obsidian" / "core-plugins.json").read_text())
    except (OSError, ValueError):
        return False
    return bool(on.get("sync")) if isinstance(on, dict) else "sync" in on


def _sync(ask: Ask, vault: Path, first: bool = False) -> None:
    """A vault shared with other devices needs a pause after each batch of changes, for the sync to catch up; a local one does
    not. Obsidian's own Sync cannot be told apart from merely being switched on, so the person says."""
    if _cloud_folder(vault):
        print("Your vault is in a synced folder, so Gardener pauses between batches of changes to let it catch up.")
        return
    now = _config().get("sync_check", _obsidian_sync_on(vault) if first else True)
    answer = ask.yes("Is this vault synced to your other devices, for example with Obsidian Sync?\n"
                     "(If so, Gardener pauses between batches of changes to let the sync catch up.)", now)
    if first or answer != now:
        _update(sync_check=answer)


def _rules(ask: Ask, vault: Path, first: bool = False) -> None:
    if (vault / "Folder Rules.md").exists():
        print("Folder Rules.md lists the folders loose notes may be moved into.")
    elif ask.yes("To move loose notes, Gardener needs a note called Folder Rules.md listing the folders it may use.\n"
                 "Create it from your folders? You can edit it afterwards.", first):
        from .cli import _rules_suggestion
        (vault / "Folder Rules.md").write_text("# Folder Rules\n\n" + _rules_suggestion(vault))
        print("  created")


def _ollama_app() -> Path | None:
    for folder in (Path("/Applications"), Path.home() / "Applications"):
        if (folder / "Ollama.app").is_dir():
            return folder / "Ollama.app"
    return None


def _ollama_exe() -> str | None:
    app = _ollama_app()
    inside = app / "Contents/Resources/ollama" if app else None
    return shutil.which("ollama") or (str(inside) if inside and inside.exists() else None)


def _start_ollama(ask: Ask) -> None:
    """An Ollama app is opened (no service, no Homebrew); otherwise Gardener serves Ollama itself."""
    if app := _ollama_app():
        print("  opening the Ollama app")
        _run(["open", "-a", str(app)])
        if not _wait(OLLAMA_PORT, 60):
            raise Stop("Ollama did not start: open the Ollama app, then run setup again")
        return
    if not _ollama_exe() and not (shutil.which("brew") and ask.yes("Ollama is missing. Install it with Homebrew?") and _brew("ollama")):
        raise Stop("install Ollama (https://ollama.com/download), then run setup again")
    if sys.platform != "darwin":
        raise Stop("start Ollama (`ollama serve`), then run setup again")
    if service.install(["ollama"], paths.home(), quiet=True) or not _wait(OLLAMA_PORT):
        raise Stop(f"Ollama did not start; see {paths.home() / 'logs' / 'ollama.log'}")


def _search(ask: Ask) -> None:
    """Ollama and its embedding model are required. One already there is used as it is."""
    print(f"Gardener compares your notes using Ollama ({EMBED_MODEL}), a small model that runs on this computer. It is required.")
    if preflight.check_ollama(OLLAMA_URL, EMBED_MODEL).level == preflight.OK:
        print("  ready")
        return
    if not _listening(OLLAMA_PORT):
        _start_ollama(ask)
        if preflight.check_ollama(OLLAMA_URL, EMBED_MODEL).level == preflight.OK:
            print("  ready")
            return
    print("  downloading the model (about 300 MB)")
    if not _run([_ollama_exe() or "ollama", "pull", EMBED_MODEL]):
        raise Stop(f"the model did not download; check your connection and run setup again (or `ollama pull {EMBED_MODEL}`)")
    record.add("model", EMBED_MODEL)
    print("  ready")


def _sign_in(ask: Ask) -> bool:
    print("  1. sign in through your browser (no key to copy)\n  2. paste an API key\n  3. not now")
    choice = ask.text("How?", "1")
    if choice == "1":
        if not shutil.which("ant") and not (shutil.which("brew") and ask.yes("The sign-in tool `ant` is missing. Install it with Homebrew?")
                                            and _brew("anthropics/tap/ant")):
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


def _waiting():
    said = []
    return lambda: said or said.append(print("  waiting until no change is being written to your vault...", flush=True))


def _pause_claude_jobs() -> None:
    states = _states() or {}
    if names := [n for n, paused in states.items() if n in schedule.PLANS and schedule.PLANS[n][2] and not paused]:
        _async(lambda: schedule.set_paused(names, True), "pause the Claude jobs")


def _claude(ask: Ask, first: bool = False) -> tuple[bool, bool]:
    """Claude is on unless the person says no; the answer is recorded in config.json either way. (before, after)"""
    before = claude_allowed(paths.home()) and not first   # a first run starts from "not on yet", so a failed sign-in can leave it off
    print(CLAUDE_TEXT)
    if not first:
        print(f"  Claude is {'on' if before else 'off'} now.")
    if not ask.yes("Use Claude?", first or before):
        _update(claude=False)
        if before:
            _pause_claude_jobs()
            print("  Claude is off. Nothing is sent, and the two jobs that use it are paused. `ant auth logout` signs you out.")
        return before, False
    if preflight.check_anthropic(DEFAULT_MODEL).level == preflight.OK:
        print("  signed in")
    elif not _sign_in(ask):
        if not before:
            _update(claude=False)
            print("  Claude stays off until a sign-in works: run setup again")
            return before, False
        print("  the sign-in does not work now: Claude stays on, and its jobs fail until it does. Run setup again to sign in.")
    _update(claude=True)
    if not before:
        print("  Claude is on")
    web = web_allowed(paths.home())
    if (said := ask.yes("Let the chat search the web and read pages when you ask it to? (what it searches for and the page addresses go to "
                        "Anthropic's web search; it is told never to include your notes)", web)) != web:
        _update(web=said)                      # a missing key means no: nothing is written unless the answer changes
    cal = calendar_allowed(paths.home())
    if (said := ask.yes("Let the chat read your Google Calendar (read-only) when you ask about your schedule? It uses Claude Code and the Google Calendar "
                        "connector you signed in to there; the dates it asks for and your events pass through Anthropic", cal)) != cal:
        _update(calendar=said)
    return before, True


def _services(ask: Ask, vault: Path, first: bool, questions: bool = True) -> None:
    if not service.supported():
        print("Background services need macOS or Linux with systemd. Run `gardener up` under your own service manager, then run setup again\n"
              "to schedule the jobs.")
        return
    managed = service.managed()
    wanted = ["temporal", "worker", *(s for n in sorted(_plugins_on()) for s in CATALOGUE[n]["services"])]
    for name, (_, question, first_default) in _extras().items():
        current = name in managed
        if ask.yes(question, first_default if first else current) if questions else current:
            wanted.append(name)
        elif current:
            with vault_lock(str(paths.home() / "snapshots.git"), _waiting()) if name in service.WRITERS else contextlib.nullcontext():
                service.uninstall([name], quiet=True)
    if not shutil.which("temporal") and not (shutil.which("brew") and ask.yes("The Temporal CLI is missing. Install it with Homebrew?")
                                             and _brew("temporal")):
        raise Stop("install the Temporal CLI (" + ("`brew install temporal`" if sys.platform == "darwin" else "https://docs.temporal.io/cli/setup-cli, or run install.sh") + "), then run setup again")
    if "temporal" not in managed and _listening(7233):
        print("  a Temporal server is running on port 7233: Gardener leaves it alone and runs its own")
    print("  starting...", flush=True)
    if service.install(wanted, paths.home(), str(vault), service.installed_rules_note(), quiet=True):
        raise Stop("the services did not start; fix what is named above and run setup again")
    if not _wait(paths.TEMPORAL_PORT):
        raise Stop(f"Temporal did not start; see {paths.home() / 'logs' / 'temporal.log'}")


def _schedule(vault: Path) -> None:
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        _async(lambda: schedule.install(str(vault), str(paths.home()), service.installed_rules_note()), "schedule the jobs")
    if "could not" in said.getvalue():
        print(said.getvalue(), end="")


def _start_jobs(ask: Ask, vault: Path, claude: bool) -> None:
    """A new set-up: every job the choices made allow is on, and each runs once now so there is something to see."""
    auto = ask.yes("Let Gardener change your notes? (No: it only lists what it would change)")
    _update(automation="on" if auto else "off")
    before = _states()
    if before is None:
        print("  Temporal is not running, so the jobs are not scheduled yet: run setup again once it is")
        return
    _schedule(vault)
    states = _states() or {}
    names = [n for n in states if n != schedule.BRIEFING and (claude or not (n in schedule.PLANS and schedule.PLANS[n][2]))]   # the briefing stays paused until asked for
    if paused := [n for n in names if states[n]]:
        _async(lambda: schedule.set_paused(paused, False), "start the jobs")
    for n in names:
        if n in JOBS:
            print(f"  on: {JOBS[n]}")
    if not claude:
        print("  off: the two jobs that use Claude")
    _async(lambda: schedule.trigger(names), "run the jobs now")
    print("Each is running once now. " + ("`gardener undo` reverses any change." if auto else "Nothing is changed, only listed."))


def _jobs(ask: Ask, vault: Path, claude: bool, claude_new: bool = False) -> None:
    """Every default is the job's state now. Only a job shown and answered differently is paused or started."""
    now = _config().get("automation", "on") != "off"
    auto = ask.yes("Let Gardener change your notes? (No: it only lists what it would change)", now)
    if auto != now:
        _update(automation="on" if auto else "off")
    if not _temporal_up():
        print("  Temporal is not running, so the jobs are not scheduled yet: run setup again once it is")
        return
    before = _states()
    if before is None:
        return
    shown = [n for n in dict.fromkeys([*JOBS, *schedule.PLANS]) if n in schedule.PLANS and (claude or not schedule.PLANS[n][2])]
    if not claude:
        print("  the two jobs that use Claude are not listed, because Claude is off")

    def default(n: str) -> bool:
        return True if n not in before or (claude_new and schedule.PLANS[n][2]) else not before[n]

    on = {shown[i] for i in ask.pick("Jobs to run (Enter keeps these)", [JOBS.get(n, n) for n in shown],
                                     [i for i, n in enumerate(shown) if default(n)])}
    after = before
    if any(n not in before for n in schedule.PLANS):
        _schedule(vault)
        after = _states() or {}
    start = [n for n in shown if after.get(n) is True and n in on]
    stop = [n for n in shown if after.get(n) is False and n not in on]
    if start:
        _async(lambda: schedule.set_paused(start, False), "start the jobs")
    if stop:
        _async(lambda: schedule.set_paused(stop, True), "pause the jobs")


def _repair(conf: dict) -> bool:
    """What a reinstall left behind is put right: a plugin turned on but no longer installed, a service that is stopped or out
    of date. On a machine that is in order this does nothing."""
    did = False
    for n in CATALOGUE:
        if n in plugins.configured() and n not in plugins.installed():
            print(f"The {n} plugin is turned on but not installed (a fresh install of Gardener has no plugins): installing it again")
            add_plugin(n)
            did = True
        elif n in plugins.installed() and _plugin_stale(n):
            print(f"The {n} plugin is older than this Gardener (reinstalling Gardener keeps plugins as they were): installing it again")
            add_plugin(n, again=True)
            did = True
    if not service.supported():
        return did
    managed = service.managed()
    known = [n for n in managed if n in ("temporal", "worker", "watcher", "keepawake", "ollama", *plugins.services(every=True))]
    if todo := service.changed(known, paths.home(), conf["vault"], service.installed_rules_note()):
        print(f"Updating services that are out of date or stopped: {', '.join(todo)}")
        service.install(todo, paths.home(), conf["vault"], service.installed_rules_note(), quiet=True)
        did = True
    states = _states() if "worker" in managed else None
    if states is not None and any(n not in states for n in schedule.PLANS):
        print("Scheduling the jobs that are missing")
        _schedule(Path(conf["vault"]).expanduser())
        did = True
    if "worker" not in managed:
        print("The background services are not installed: choose Background services below.")
    return did


def _menu(ask: Ask, vault: Path) -> int:
    on = _plugins_on()
    plug = ", ".join(f"{info['name']}: {'on' if n in on else 'off'}" for n, info in CATALOGUE.items())
    states = _states()
    jobs = "Temporal is not running"
    if states is not None:
        mine = [states[n] for n in schedule.PLANS if n in states]
        jobs = f"{mine.count(False)} on, {mine.count(True)} off" if mine else "none scheduled"
    managed = service.managed() if service.supported() else []
    background = (", ".join(f"{label}: {'on' if n in managed else 'off'}" for n, (label, _, _) in _extras().items())
                  if service.supported() else "not available here")
    print(f"\nGardener is set up for {vault}\n")
    items = [("Add-ons", plug), ("Claude", "on" if claude_allowed(paths.home()) else "off"), ("Jobs", jobs),
             ("Background options", background), ("Go through everything", "")]
    for i, (title, now) in enumerate(items):
        print(f"  {i + 1}. {title:22}{f'({now})' if now else ''}")
    while True:
        a = ask.text("Type a number to change it, or press Enter to leave everything as it is")
        if not a:
            return 0
        if a.isdigit() and 0 < int(a) <= len(items):
            return int(a)
        print(f"  a number from 1 to {len(items)}, or Enter")


def _index(vault: Path) -> None:
    """Build the search index now, so that search works as soon as set-up ends."""
    print("\nReading your notes for search...", flush=True)
    try:
        from .activities import _embedder
        from .sqlite_index import SqliteIndex
        from .vault import scan_vault
        notes = scan_vault(str(vault), DriftConfig().index_ignore_dirs)
        index = SqliteIndex(str(paths.home() / "index.db"), _embedder(OLLAMA_URL, EMBED_MODEL))
        try:
            index.index_notes(notes)
        finally:
            index.db.close()
        print(f"  {len(notes)} notes ready to search")
    except Exception as e:  # noqa: BLE001 - the first job builds it anyway
        print(f"  could not do it now ({type(e).__name__}); the first job will")


def _finish(vault: Path, check: bool) -> int:
    ready = True
    if check:
        time.sleep(3 if _temporal_up() else 0)   # give a new worker a moment to poll
        from .cli import doctor
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            ready = doctor([]) == 0
        problems = [line for line in said.getvalue().splitlines() if line.startswith(("[FAIL]", "[warn]"))]
        print("\n".join(["", *problems]) if problems else "\nEverything is working." if ready else said.getvalue())
    print()
    if "ui" in _plugins_on():
        print(f"  Search your notes:     {UI_ADDRESS}")
    print(f"  Watch the jobs:        {paths.TEMPORAL_UI}\n"
          "  See what changed:      gardener history log\n"
          "  Undo a change:         gardener undo --list\n"
          "  Change these choices:  gardener setup\n"
          "  Remove Gardener:       gardener uninstall")
    return 0 if ready else 1


def _first(ask: Ask) -> int:
    print("Gardener setup. Press Enter to accept the answer in [brackets]. Capital Y means Enter says yes.\n"
          "Every change Gardener makes to a note can be undone.")
    step = iter(range(1, 7))
    _title(next(step), 6, "Your notes")
    vault = _vault(ask)
    _update(vault=str(vault))
    _sync(ask, vault, first=True)
    _title(next(step), 6, "Search")
    _search(ask)
    _title(next(step), 6, "Claude")
    _claude(ask, first=True)
    _title(next(step), 6, "Add-ons")
    added = _plugins(ask, first=True)
    _title(next(step), 6, "Running in the background")
    print("Gardener starts when you log in and works on its own.")
    _services(ask, vault, first=True)
    _sign_ins(ask, added)
    _index(vault)
    _title(next(step), 6, "Jobs")
    _rules(ask, vault, first=True)
    _start_jobs(ask, vault, claude_allowed(paths.home()))
    return _finish(vault, check=True)


def _later(ask: Ask, conf: dict) -> int:
    vault = Path(conf["vault"]).expanduser()
    if not vault.is_dir():
        raise Stop(f"your vault {vault} is not there. To use another vault: `gardener uninstall` (keep the backup), then `gardener setup`")
    print("Gardener setup.")
    repaired = _repair(conf)
    choice = _menu(ask, vault)
    if choice == 0:
        if not repaired:
            print("Nothing was changed.")
        return _finish(vault, check=repaired)
    if choice == 1:
        added = _plugins(ask, first=False)
        _services(ask, vault, first=False, questions=False)
        _sign_ins(ask, added)
    elif choice == 2:
        before, after = _claude(ask)
        if after and not before:
            _jobs(ask, vault, True, claude_new=True)
    elif choice == 3:
        _jobs(ask, vault, claude_allowed(paths.home()))
    elif choice == 4:
        _services(ask, vault, first=False)
    else:
        step = iter(range(1, 7))
        _title(next(step), 6, "Search")
        _search(ask)
        _sync(ask, vault)
        _rules(ask, vault)
        _title(next(step), 6, "Claude")
        before, after = _claude(ask)
        _title(next(step), 6, "Add-ons")
        added = _plugins(ask, first=False)
        _title(next(step), 6, "Running in the background")
        _services(ask, vault, first=False)
        _title(next(step), 6, "Jobs")
        _jobs(ask, vault, after, claude_new=after and not before)
        _title(next(step), 6, "Sign-ins")
        _sign_ins(ask, added)
        _index(vault)
    return _finish(vault, check=True)


def _own_server() -> None:
    """Set-up and uninstall work only on Gardener's own Temporal server, which the services use: a TEMPORAL_ADDRESS left in the
    shell for another server must not get its schedules created or deleted."""
    if os.environ.pop("TEMPORAL_ADDRESS", None):
        print(f"ignoring TEMPORAL_ADDRESS: Gardener uses its own server on {paths.temporal_address()}")


def repair() -> int:
    """`gardener setup --repair`, run after an upgrade: restart what is out of date or stopped and bring the jobs up to this
    version. Asks nothing, and keeps each job on or off as it is."""
    _own_server()
    conf = _config()
    if not conf.get("vault"):
        return 0
    _repair(conf)
    if _states():
        _schedule(Path(conf["vault"]).expanduser())
    if not service.supported():
        return 0
    managed = [n for n in service.managed() if n in plugins.services(every=True) or n in ("temporal", "worker", "watcher")]
    return int(bool(service.changed(managed, paths.home(), conf["vault"], service.installed_rules_note())))


def setup(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener setup", description="Set Gardener up, or change how it is set up. Enter takes the default; "
                                 "on a later run Enter changes nothing.")
    ap.add_argument("--repair", action="store_true", help="only restart what an upgrade left out of date; asks nothing")
    if ap.parse_args(argv).repair:
        return repair()
    if not sys.stdin.isatty():
        print("`gardener setup` asks questions: run it in a terminal", file=sys.stderr)
        return 2
    _own_server()
    ask = Ask()
    try:
        conf = _config()
        return _later(ask, conf) if conf.get("vault") else _first(ask)
    except Left as e:
        print(f"\n{e}")
        return 0     # leaving part-way is not a failure: what was done stays done, and setup carries on from there next time
    except Stop as e:
        print(f"\n{e}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- uninstall

def _inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


def _carries(note: Path, source_id: str) -> bool:
    """Whether the note's frontmatter still holds the id it was imported under."""
    text = note.read_text(encoding="utf-8-sig", errors="replace")
    return text.startswith("---") and source_id in text[3:].split("\n---", 1)[0]


def imported_notes(home: Path, vault: str) -> list[Path]:
    """Notes the import created that are still there. Only Markdown files inside the vault that still carry the import's own
    id are offered: a note of the person's own can end up at a path an imported one once had."""
    if not vault or not (home / "state.db").exists():
        return []
    db = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)
    try:
        rows = db.execute("select source_id, path from imports").fetchall()
    except sqlite3.Error:
        return []
    finally:
        db.close()
    root, out = Path(vault).expanduser(), []
    for source_id, rel in rows:
        note = root / str(rel)
        try:
            ok = note.suffix == ".md" and note.is_file() and not note.is_symlink() and _inside(note, root) and note.resolve() != root.resolve() and _carries(note, str(source_id))
        except (OSError, ValueError):
            ok = False
        if ok:
            out.append(note)
    return out


def data_problem(home: Path, vault: str, backups: Path) -> str:
    """Why the data folder must not be moved or deleted, or "". GARDENER_HOME can point anywhere."""
    h = home.resolve()
    if h in (Path.home().resolve(), Path(h.anchor)):
        return "it is your home folder, or the top of the disk"
    if any((d / ".obsidian").is_dir() for d in (h, *h.parents)):
        return "it is in an Obsidian vault"
    if any(Path(k).resolve().is_relative_to(h) for k in known_vaults()) or any(d.is_dir() for d in h.rglob(".obsidian")):
        return "it contains an Obsidian vault"
    if vault:
        v = Path(vault).expanduser().resolve()
        if v.is_relative_to(h):
            return "it contains your vault"
        if h.is_relative_to(v):
            return "it is inside your vault"
        if _inside(backups, v):
            return f"the backup folder {backups} would be inside your vault"
    if not ((home / "config.json").is_file() or (home / "state.db").is_file()):
        return "it holds neither config.json nor state.db, so it may not be Gardener's"
    return ""


async def drop_temporal(client) -> tuple[list[str], int]:
    """Pause and delete Gardener's schedules and stop its running workflows; nothing else on the server is touched."""
    names = list(await schedule.schedule_states(client))
    for n in names:
        h = client.get_schedule_handle(n)
        await h.pause(note="gardener uninstall")
        await h.delete()
    stopped = 0
    async for wf in client.list_workflows('ExecutionStatus="Running"'):
        if wf.id.startswith("gardener-"):
            await client.get_workflow_handle(wf.id, run_id=wf.run_id).terminate(reason="gardener uninstall")
            stopped += 1
    return names, stopped


async def _drop_now() -> tuple[list[str], int]:
    return await drop_temporal(await schedule._client())


def _describe(kind: str, name: str) -> str:
    return f"{BREW.get(name, name)} (Homebrew {name})" if kind == "brew" else f"the search model {name} (about 300 MB)" if kind == "model" else f"{kind} {name}"


def _how_to_remove(kind: str, name: str) -> str:
    return f"HOMEBREW_NO_AUTOREMOVE=1 brew uninstall --formula {name}" if kind == "brew" else f"ollama rm {name}" if kind == "model" else ""


def uninstall(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="gardener uninstall", description="Remove Gardener, step by step. Your vault and notes stay.").parse_args(argv)
    if not sys.stdin.isatty():
        print("`gardener uninstall` asks questions: run it in a terminal", file=sys.stderr)
        return 2
    _own_server()
    ask = Ask()
    home, vault, backups = paths.home(), paths.vault_default() or "", Path.home() / "gardener-backups"
    services = service.managed() if service.supported() else []
    problem = data_problem(home, vault, backups) if home.exists() else ""
    notes = [] if problem else imported_notes(home, vault)
    recorded = record.read()
    print("This removes Gardener from this computer. Your vault and your notes stay.\n\n"
          f"  Your vault:                    {vault or 'not set'}\n"
          f"  Gardener's settings, history:  {home if home.exists() else 'none'}{f' (it stays: {problem})' if problem else ''}\n"
          f"  Meeting notes it created:      {len(notes)}\n"
          f"  Also installed by setup:       {', '.join(_describe(*e) for e in recorded) or 'nothing'}")
    try:
        if not ask.yes("\nRemove Gardener?", True):
            raise Stop("nothing was changed")
        delete = False
        if home.exists() and not problem and not ask.yes(
                "Keep a backup of your settings and history, so changes can still be undone later? (Sign-ins are always deleted)", True):
            if ask.text("Without a backup you cannot undo past changes. Type delete to confirm") != "delete":
                raise Stop("nothing was changed")
            delete = True
        move_notes = bool(notes) and ask.yes(f"Also move the {len(notes)} meeting note(s) it created out of your vault, into the backup folder?", False)
        remove = [e for e in recorded if ask.yes(f"Also remove {_describe(*e)}? Setup installed it, but other programs may use it now", False)]
        program = _installer() == "pipx" and ask.yes("Also remove the gardener program?", True)
    except Stop as e:
        print(f"\n{e}", file=sys.stderr)
        return 1

    backup = backups / datetime.now().strftime("%Y%m%d-%H%M%S")
    lockable = home.exists() and (not problem or (home / "snapshots.git.lock").exists())
    with vault_lock(str(home / "snapshots.git"), _waiting()) if lockable else contextlib.nullcontext():
        if _temporal_up():
            if _async(_drop_now, "remove the schedules"):
                print("\nThe jobs are stopped.")
        else:
            print(f"Gardener's Temporal server is not running at {paths.temporal_address()}; its schedules are kept in the data folder")
        if writers := [s for s in services if s in service.WRITERS]:
            service.uninstall(writers, quiet=True)   # holding the lock: nothing is half-way through writing a note
    for model in (name for kind, name in remove if kind == "model"):   # before Gardener's own Ollama service stops
        if _listening(OLLAMA_PORT) and _run([_ollama_exe() or "ollama", "rm", model]):
            record.remove("model", model)
        else:
            print(f"could not remove the model: Ollama is not running. Later: `ollama rm {model}`")
    if rest := [s for s in services if s not in service.WRITERS]:
        service.uninstall(rest, quiet=True)
        if "ollama" in rest:
            print("Ollama was running as a Gardener service and has stopped. If something else needs it, open the Ollama app or run `ollama serve`.")
    def backup_folder() -> Path:   # only its owner may look inside, in every case
        backups.mkdir(mode=0o700, exist_ok=True)
        backups.chmod(0o700)
        backup.mkdir(mode=0o700, exist_ok=True)
        return backup

    if move_notes:
        backup_folder()
        root = Path(vault).expanduser()
        for note in notes:
            to = backup / "notes" / note.relative_to(root)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(note, to)
        print(f"moved {len(notes)} imported note(s) to {backup / 'notes'}")
    if home.exists() and not problem:
        for name in SECRETS:
            (home / name).unlink(missing_ok=True)
        if delete:
            shutil.rmtree(home)
            print(f"deleted {home}")
        else:
            shutil.move(home, backup_folder() / "gardener-home")
            print(f"moved {home} to {backup / 'gardener-home'}")
    if backups.exists():
        backups.chmod(0o700)
    for kind, name in remove:
        if kind == "brew" and _run(["brew", "uninstall", "--formula", name], env={"HOMEBREW_NO_AUTOREMOVE": "1"}):
            record.remove(kind, name)

    print("\nGardener is removed. Still on this computer:")
    for kind, name in record.read():
        print(f"  {_describe(kind, name)}, installed by setup: `{_how_to_remove(kind, name)}`")
    if shutil.which("ant"):
        print("  your Claude sign-in: `ant auth logout`")
    print("  pipx, Python and git: other programs use them, so Gardener never removes them")
    if vault:
        print(f"  your vault: {vault}")
    if (backup / "gardener-home").exists():
        print(f"\nTo restore: install Gardener again, then `mv {backup / 'gardener-home'} {home}` and run `gardener setup`.")
    if (backup / "notes").exists():
        print(f"The imported notes are in {backup / 'notes'}: move them back into your vault to restore them.")
    if program:
        print("\nRemoving the program.")
        sys.stdout.flush()
        os.execvp("pipx", ["pipx", "uninstall", Path(sys.prefix).name])   # replaces this process: it removes its own files
        return 0
    if _installer() == "pipx":
        print("The program is still installed: `pipx uninstall obsidian-gardener` removes it.")
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "uninstall":
        return uninstall(argv[1:])
    return setup(argv)
