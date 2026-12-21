"""Background services (launchd on macOS, systemd user units on Linux) so Gardener's Temporal server and worker survive a reboot. `gardener setup` installs them for you.

  python -m gardener.service plist [--only NAME]     print the plists (writes nothing)
  python -m gardener.service install [--only NAME]   write ~/Library/LaunchAgents/com.gardener.*.plist and load them
                                                     (Temporal, the worker and those of plugins turned on;
                                                     add watcher, keepawake, ollama with --only)
  python -m gardener.service uninstall | status

A service whose plist is unchanged and loaded is left running. Restarting the worker or the watcher waits until no change is
being written to the vault. Stop any copies started by hand first (Temporal holds port 7234, Ollama 11434). `ollama` runs
`ollama serve` for the embeddings. Services restart on crash (KeepAlive); logs go to ~/.gardener/logs/."""
from __future__ import annotations
import argparse, importlib.util, os, plistlib, re, shlex, shutil, socket, subprocess, sys, time
from importlib import metadata
from pathlib import Path
from . import plugins
from .paths import HOME, TEMPORAL_PORT, temporal_server_args

PREFIX = "com.gardener"
REPO = Path(__file__).resolve().parent.parent
WRITERS = ("worker", "watcher")     # services that change the vault: restarted only while holding the vault lock


def _mac() -> bool:
    return sys.platform == "darwin"


def supported() -> bool:
    """Whether Gardener can run its servers as background services here: macOS (launchd), or Linux with systemd."""
    return _mac() or (sys.platform.startswith("linux") and shutil.which("systemctl") is not None)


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
    }
    if _mac():
        cmds["ollama"] = ([shutil.which("ollama") or "/usr/local/bin/ollama", "serve"], {})   # embeddings for the search index (Linux: Ollama's own installer sets up its service)
        cmds["keepawake"] = (["/usr/bin/caffeinate", "-s"], {})   # -s: stay awake while on AC power (schedules only fire while the Mac is awake)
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


def unit_path(name: str) -> Path:
    return Path.home() / ".config/systemd/user" / f"gardener-{name}.service"


def spec_path(name: str) -> Path:
    return plist_path(name) if _mac() else unit_path(name)


def _quote(arg: str) -> str:
    """One word of a systemd command line (spaces and quotes survive; `%` is doubled because systemd reads it as a specifier)."""
    arg = arg.replace("%", "%%")
    return arg if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", arg) else '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def unit_text(name: str, spec: dict) -> str:
    """The systemd user unit for a service spec (the same spec the launchd plist is made from)."""
    env = "".join(f"Environment={_quote(f'{k}={v}')}\n" for k, v in spec["EnvironmentVariables"].items())
    log = spec["StandardOutPath"]
    return (f"[Unit]\nDescription=Obsidian Gardener {name}\n\n[Service]\nExecStart={' '.join(_quote(a) for a in spec['ProgramArguments'])}\n"
            f"WorkingDirectory={_quote(spec['WorkingDirectory'])}\n{env}Restart=always\nRestartSec={spec['ThrottleInterval']}\n"
            f"StandardOutput=append:{log}\nStandardError=append:{log}\n\n[Install]\nWantedBy=default.target\n")


def render(name: str, spec: dict) -> bytes:
    return plistlib.dumps(spec) if _mac() else unit_text(name, spec).encode()


def _systemctl(*a: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True)


def _unit(name: str) -> str:
    return f"gardener-{name}.service"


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
    if not _mac():
        return sorted(p.stem.removeprefix("gardener-") for p in unit_path("x").parent.glob("gardener-*.service"))
    return sorted(p.stem.removeprefix(f"{PREFIX}.") for p in (Path.home() / "Library/LaunchAgents").glob(f"{PREFIX}.*.plist"))


def loaded(name: str) -> bool:
    if not _mac():
        return _systemctl("is-active", "--quiet", _unit(name)).returncode == 0
    return _launchctl("print", f"gui/{os.getuid()}/{PREFIX}.{name}").returncode == 0


def installed_args(name: str) -> list[str]:
    """The command line in the plist there is now, or [] if there is none (or it cannot be read)."""
    if not _mac():
        try:
            line = next(l for l in unit_path(name).read_text().splitlines() if l.startswith("ExecStart="))
            return [w.replace("%%", "%") for w in shlex.split(line.removeprefix("ExecStart="))]
        except (OSError, StopIteration, ValueError):
            return []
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
            same = spec_path(n).read_bytes() == render(n, all_specs[n])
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
            out[n] = f"{spec_path(n)} cannot be read"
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
        _launchctl("bootout", f"gui/{uid}/{PREFIX}.{n}") if _mac() else _systemctl("stop", _unit(n))
    ports = {"temporal": TEMPORAL_PORT, "ollama": 11434, **{n: port for n, (_, port) in plugins.services(every=True).items() if port}}
    for n in names:
        if n in ports and not _freed(ports[n]):
            print(f"port {ports[n]} is in use: stop the {n} started by hand first"
                  + (" (or quit the Ollama app)" if n == "ollama" else ""), file=sys.stderr)
            return 1
    failed = 0
    if not _mac():
        for n in names:
            unit_path(n).parent.mkdir(parents=True, exist_ok=True)
            unit_path(n).write_bytes(render(n, all_specs[n]))
        _systemctl("daemon-reload")
    for n in names:
        if _mac():
            path = plist_path(n)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps(all_specs[n]))
            r = _launchctl("bootstrap", f"gui/{uid}", str(path))
        else:
            r = _systemctl("enable", "--now", _unit(n))
        failed |= r.returncode != 0
        if r.returncode or not quiet:
            print(f"{n}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()}")
    if not _mac() and not _lingering():
        print("note: these stop when you log out. To keep them running (and start them at boot), run once: loginctl enable-linger $USER")
    return int(failed)


def _lingering() -> bool:
    """Whether this user's services keep running without a login session (Linux)."""
    r = subprocess.run(["loginctl", "show-user", os.environ.get("USER", ""), "--property=Linger", "--value"], capture_output=True, text=True)
    return r.returncode != 0 or r.stdout.strip() == "yes"   # cannot tell: say nothing


def stop(names: list[str]) -> None:
    """Stop the services named and keep their files: installing them again starts them."""
    for n in names:
        _launchctl("bootout", f"gui/{os.getuid()}/{PREFIX}.{n}") if _mac() else _systemctl("stop", _unit(n))


def uninstall(names: list[str], quiet: bool = False) -> int:
    """Stop and remove the services named. It does not take the vault lock: whoever stops the worker holds it."""
    for n in names:
        if _mac():
            _launchctl("bootout", f"gui/{os.getuid()}/{PREFIX}.{n}")
        else:
            _systemctl("disable", "--now", _unit(n))
        spec_path(n).unlink(missing_ok=True)
        if not quiet:
            print(f"{n}: removed")
    if not _mac() and names:
        _systemctl("daemon-reload")
    return 0


def status(names: list[str]) -> int:
    for n in names:
        if not _mac():
            out = _systemctl("show", _unit(n), "--property=ActiveState,MainPID")
            info = dict(l.partition("=")[::2] for l in out.stdout.splitlines())
            print(f"{n:10} {info.get('ActiveState', 'not loaded')}" + (f", pid {info['MainPID']}" if info.get("MainPID", "0") != "0" else ""))
            continue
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
    if not supported() and a.cmd != "plist":
        print("`gardener service` needs macOS (launchd) or Linux with systemd. Elsewhere, run `gardener up` under your own service manager.", file=sys.stderr)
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
            print(f"# {spec_path(n)}\n{render(n, specs(home, vault=a.vault, rules_note=a.rules_note)[n]).decode()}")
        return 0
    return {"install": lambda: install(names, home, a.vault, a.rules_note), "uninstall": lambda: uninstall(names), "status": lambda: status(names)}[a.cmd]()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
