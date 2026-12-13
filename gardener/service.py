"""launchd services (macOS) so the Temporal dev server and the Gardener worker survive a reboot.

  python -m gardener.service plist [--only NAME]     print the plists (writes nothing)
  python -m gardener.service install [--only NAME]   write ~/Library/LaunchAgents/com.gardener.*.plist and load them
                                                     (Temporal, the worker and the ui; add watcher, keepawake, ollama with --only)
  python -m gardener.service uninstall | status

Stop any copies started by hand first (Temporal holds port 7233, Ollama 11434). `ollama` runs `ollama serve` for the embeddings, so
the index keeps its vectors after a reboot. Services restart on crash (KeepAlive); logs go to ~/.gardener/logs/."""
from __future__ import annotations
import argparse, os, plistlib, shutil, socket, subprocess, sys
from pathlib import Path
from .paths import HOME

PREFIX = "com.gardener"
REPO = Path(__file__).resolve().parent.parent


def specs(home: Path, repo: Path = REPO, python: str | None = None, temporal: str | None = None,
          vault: str = "", rules_note: str = "Folder Rules.md") -> dict[str, dict]:
    py = python or sys.executable                       # the interpreter running this command: the venv or pipx env it was installed in
    tb = temporal or shutil.which("temporal") or str(Path.home() / ".local/bin/temporal")
    logs = home / "logs"
    path = ":".join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
    cmds = {
        "temporal": ([tb, "server", "start-dev", "--db-filename", str(home / "temporal.db")], {}),
        "worker": ([py, "-m", "gardener.worker"], {"GARDENER_ROLE": "control"}),
        "ui": ([py, "-m", "gardener.web", "--no-open"], {}),   # http://127.0.0.1:8765, this computer only
        "ollama": ([shutil.which("ollama") or "/usr/local/bin/ollama", "serve"], {}),  # embeddings for the search index
        # -s: stay awake while on AC power (schedules only fire while the Mac is awake)
        "keepawake": (["/usr/bin/caffeinate", "-s"], {}),
    }
    if vault:                           # the watcher needs an explicit vault: never guess one
        cmds["watcher"] = ([py, "-m", "gardener.watch", "--vault", str(Path(vault).expanduser()), "--rules-note", rules_note], {})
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


def _port_open(port: int = 7233) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def install(names: list[str], home: Path, vault: str = "", rules_note: str = "Folder Rules.md") -> int:
    uid, all_specs = os.getuid(), specs(home, vault=vault, rules_note=rules_note)
    (home / "logs").mkdir(parents=True, exist_ok=True)
    for n in names:                     # reload cleanly if we already manage it
        _launchctl("bootout", f"gui/{uid}/{PREFIX}.{n}")
    if "temporal" in names and _port_open():
        print("port 7233 is in use: stop the Temporal dev server started by hand first", file=sys.stderr)
        return 1
    if "ui" in names and _port_open(8765):
        print("port 8765 is in use: stop a `gardener ui` started by hand first", file=sys.stderr)
        return 1
    if "ollama" in names and _port_open(11434):
        print("port 11434 is in use: stop the Ollama started by hand (or quit the Ollama app) first", file=sys.stderr)
        return 1
    for n in names:
        path = plist_path(n)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps(all_specs[n]))
        r = _launchctl("bootstrap", f"gui/{uid}", str(path))
        print(f"{n}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()}")
    return 0


def uninstall(names: list[str]) -> int:
    for n in names:
        _launchctl("bootout", f"gui/{os.getuid()}/{PREFIX}.{n}")
        plist_path(n).unlink(missing_ok=True)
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
    ap.add_argument("--only", action="append", choices=["temporal", "worker", "ui", "watcher", "keepawake", "ollama"])
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--vault", default="", help="vault the watcher service watches (required for the watcher)")
    ap.add_argument("--rules-note", default="Folder Rules.md", help="the reorg rules note (the watcher never counts it as a loose note)")
    a = ap.parse_args(argv)
    if sys.platform != "darwin" and a.cmd != "plist":
        print("`gardener service` uses macOS launchd. Elsewhere, run `gardener up` under your own service manager.", file=sys.stderr)
        return 2
    home = Path(a.home).expanduser()
    every = ["temporal", "worker", "ui", "watcher", "keepawake", "ollama"]
    # installing adds only what every setup needs; the rest is opt-in with --only. Removing and status cover everything.
    names = a.only or (every if a.cmd in ("uninstall", "status") else ["temporal", "worker", "ui"])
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
