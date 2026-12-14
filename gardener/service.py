"""launchd services (macOS) so Gardener's Temporal server and worker survive a reboot. `gardener setup` installs them for you.

  python -m gardener.service plist [--only NAME]     print the plists (writes nothing)
  python -m gardener.service install [--only NAME]   write ~/Library/LaunchAgents/com.gardener.*.plist and load them
                                                     (Temporal, the worker and those of plugins turned on;
                                                     add watcher, keepawake, ollama with --only)
  python -m gardener.service uninstall | status

A service whose plist is unchanged and loaded is left running. Restarting the worker or the watcher waits until no change is
being written to the vault. Stop any copies started by hand first (Temporal holds port 7234, Ollama 11434). `ollama` runs
`ollama serve` for the embeddings. Services restart on crash (KeepAlive); logs go to ~/.gardener/logs/."""
from __future__ import annotations
import argparse, importlib.util, os, plistlib, shutil, socket, subprocess, sys, time
from importlib import metadata
from pathlib import Path
from . import plugins
from .paths import HOME, TEMPORAL_PORT, temporal_server_args

PREFIX = "com.gardener"
REPO = Path(__file__).resolve().parent.parent
WRITERS = ("worker", "watcher")     # services that change the vault: restarted only while holding the vault lock


def _version() -> str:
    """The version and when its files were last written: a new build under the same version number counts too."""
    try:
        version = metadata.version("obsidian-gardener")
    except metadata.PackageNotFoundError:
        version = "unknown"
    return f"{version}+{int(max(f.stat().st_mtime for f in Path(__file__).parent.glob('*.py')))}"


def specs(home: Path, repo: Path = REPO, python: str | None = None, temporal: str | None = None,
          vault: str = "", rules_note: str = "Folder Rules.md") -> dict[str, dict]:
    py = python or sys.executable                       # the interpreter running this command: the venv or pipx env it was installed in
    tb = temporal or shutil.which("temporal") or str(Path.home() / ".local/bin/temporal")
    logs = home / "logs"
    path = ":".join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
    # the version is in the plist of every Python service, so that after an upgrade setup sees a changed plist and restarts it
    gardener = {"GARDENER_VERSION": _version()}
    cmds = {
        "temporal": ([tb, *temporal_server_args(home / "temporal.db")], {}),
        "worker": ([py, "-m", "gardener.worker"], {"GARDENER_ROLE": "control", **gardener}),
        "ollama": ([shutil.which("ollama") or "/usr/local/bin/ollama", "serve"], {}),  # embeddings for the search index
        # -s: stay awake while on AC power (schedules only fire while the Mac is awake)
        "keepawake": (["/usr/bin/caffeinate", "-s"], {}),
    }
    cmds |= {name: ([py, "-m", *args], gardener) for name, (args, _) in plugins.services(every=True).items()}
    if vault:                           # the watcher needs an explicit vault: never guess one
        cmds["watcher"] = ([py, "-m", "gardener.watch", "--vault", str(Path(vault).expanduser()), "--rules-note", rules_note], gardener)
    return {name: {
        "Label": f"{PREFIX}.{name}", "ProgramArguments": args, "WorkingDirectory": str(repo if (repo / "pyproject.toml").exists() else home),
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
        "StandardOutPath": str(logs / f"{name}.log"), "StandardErrorPath": str(logs / f"{name}.log"),
        "EnvironmentVariables": {"PATH": path, "HOME": str(Path.home()), **env}}
        for name, (args, env) in cmds.items()}


def plist_path(name: str) -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{PREFIX}.{name}.plist"


def _launchctl(*a: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *a], capture_output=True, text=True)


def _port_open(port: int = TEMPORAL_PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _freed(port: int) -> bool:
    """A service stopped a moment ago can hold its port for a little while."""
    for _ in range(20):
        if not _port_open(port):
            return True
        time.sleep(0.25)
    return False


def managed() -> list[str]:
    """Every service there is a launchd file for, including one whose plugin has since been removed."""
    return sorted(p.stem.removeprefix(f"{PREFIX}.") for p in (Path.home() / "Library/LaunchAgents").glob(f"{PREFIX}.*.plist"))


def loaded(name: str) -> bool:
    return _launchctl("print", f"gui/{os.getuid()}/{PREFIX}.{name}").returncode == 0


def installed_args(name: str) -> list[str]:
    """The command line in the plist there is now, or [] if there is none (or it cannot be read)."""
    try:
        return list(plistlib.loads(plist_path(name).read_bytes()).get("ProgramArguments", []))
    except (OSError, ValueError, plistlib.InvalidFileException):
        return []


def installed_rules_note(default: str = "Folder Rules.md") -> str:
    """The rules note the watcher service was given, so that rewriting its plist keeps it."""
    args = installed_args("watcher")
    return args[args.index("--rules-note") + 1] if "--rules-note" in args[:-1] else default


def changed(names: list[str], home: Path, vault: str = "", rules_note: str = "Folder Rules.md") -> list[str]:
    """Those of `names` whose plist would be different, or that are not loaded. Those that cannot be built are left out."""
    all_specs = specs(home, vault=vault, rules_note=rules_note)
    out = []
    for n in names:
        if n not in all_specs:
            continue
        try:
            same = plist_path(n).read_bytes() == plistlib.dumps(all_specs[n])
        except OSError:
            same = False
        if not (same and loaded(n)):
            out.append(n)
    return out


def problems() -> dict[str, str]:
    """{service: what is wrong} for installed services that cannot run: a Python module that is gone (one whose plugin was
    removed), or a program that is missing. For `gardener doctor`."""
    out = {}
    for n in managed():
        args = installed_args(n)
        if not args:
            out[n] = f"{plist_path(n)} cannot be read"
        elif "-m" in args[:-1]:
            module = args[args.index("-m") + 1]
            try:
                found = importlib.util.find_spec(module) is not None
            except (ImportError, ValueError):
                found = False
            if not found:
                out[n] = f"runs {module}, which is not installed: run `gardener setup` to repair it"
        elif not Path(args[0]).exists():
            out[n] = f"runs {args[0]}, which is not there: run `gardener setup` to repair it"
    return out


def install(names: list[str], home: Path, vault: str = "", rules_note: str = "Folder Rules.md", quiet: bool = False) -> int:
    """Write and load the services named. One that is unchanged and loaded is not touched."""
    from .snapshot import vault_lock
    uid, all_specs = os.getuid(), specs(home, vault=vault, rules_note=rules_note)
    if missing := [n for n in names if n not in all_specs]:
        print(f"cannot set up {', '.join(missing)}: " + ("the watcher needs your vault" if "watcher" in missing else "its plugin is not installed"),
              file=sys.stderr)
        return 1
    todo = changed(names, home, vault, rules_note)
    for n in names:
        if n not in todo and not quiet:
            print(f"{n}: unchanged")
    if not todo:
        return 0
    (home / "logs").mkdir(parents=True, exist_ok=True)
    if any(n in WRITERS for n in todo):   # never stop a worker or watcher half-way through writing a note
        with vault_lock(str(home / "snapshots.git"), lambda: print("  waiting for a change being written to the vault to finish", flush=True)):
            return _load(todo, all_specs, uid, quiet)
    return _load(todo, all_specs, uid, quiet)


def _load(names: list[str], all_specs: dict, uid: int, quiet: bool = False) -> int:
    for n in names:                     # reload cleanly if we already manage it
        _launchctl("bootout", f"gui/{uid}/{PREFIX}.{n}")
    ports = {"temporal": TEMPORAL_PORT, "ollama": 11434, **{n: port for n, (_, port) in plugins.services(every=True).items() if port}}
    for n in names:
        if n in ports and not _freed(ports[n]):
            print(f"port {ports[n]} is in use: stop the {n} started by hand first"
                  + (" (or quit the Ollama app)" if n == "ollama" else ""), file=sys.stderr)
            return 1
    failed = 0
    for n in names:
        path = plist_path(n)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps(all_specs[n]))
        r = _launchctl("bootstrap", f"gui/{uid}", str(path))
        failed |= r.returncode != 0
        if r.returncode or not quiet:
            print(f"{n}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()}")
    return int(failed)


def stop(names: list[str]) -> None:
    """Stop the services named and keep their files: installing them again starts them."""
    for n in names:
        _launchctl("bootout", f"gui/{os.getuid()}/{PREFIX}.{n}")


def uninstall(names: list[str], quiet: bool = False) -> int:
    """Stop and remove the services named. It does not take the vault lock: whoever stops the worker holds it."""
    for n in names:
        _launchctl("bootout", f"gui/{os.getuid()}/{PREFIX}.{n}")
        plist_path(n).unlink(missing_ok=True)
        if not quiet:
            print(f"{n}: removed")
    return 0


def status(names: list[str]) -> int:
    for n in names:
        out = _launchctl("print", f"gui/{os.getuid()}/{PREFIX}.{n}")
        info = {k.strip(): v.strip() for k, _, v in (l.partition("=") for l in out.stdout.splitlines()) if k.strip() in ("state", "pid")}
        print(f"{n:10} {'not loaded' if out.returncode else ', '.join(f'{k} {v}' for k, v in info.items())}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["plist", "install", "uninstall", "status"])
    extra = list(plugins.services(every=True))
    ap.add_argument("--only", action="append", choices=sorted({"temporal", "worker", "watcher", "keepawake", "ollama", *extra, *managed()}))
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--vault", default="", help="vault the watcher service watches (required for the watcher)")
    ap.add_argument("--rules-note", default="Folder Rules.md", help="the reorg rules note (the watcher never counts it as a loose note)")
    a = ap.parse_args(argv)
    if sys.platform != "darwin" and a.cmd != "plist":
        print("`gardener service` uses macOS launchd. Elsewhere, run `gardener up` under your own service manager.", file=sys.stderr)
        return 2
    home = Path(a.home).expanduser()
    every = sorted({"temporal", "worker", "watcher", "keepawake", "ollama", *extra, *managed()})
    # installing adds only what every setup needs; the rest is opt-in with --only. Removing and status cover everything.
    names = a.only or (every if a.cmd in ("uninstall", "status") else ["temporal", "worker", *plugins.services()])
    if "watcher" in names and not a.vault and a.cmd in ("plist", "install"):
        print("the watcher needs --vault <path to your vault>", file=sys.stderr)
        return 2
    if a.cmd == "plist":
        for n in names:
            print(f"# {plist_path(n)}\n{plistlib.dumps(specs(home, vault=a.vault, rules_note=a.rules_note)[n]).decode()}")
        return 0
    return {"install": lambda: install(names, home, a.vault, a.rules_note), "uninstall": lambda: uninstall(names), "status": lambda: status(names)}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
