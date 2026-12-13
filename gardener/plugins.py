"""Optional features, installed as separate packages and turned on per vault.

A plugin package names one `Plugin` object under the entry-point group `gardener.plugins`. Installing it adds its commands;
nothing runs until it is turned on (`"plugins": ["wispr"]` in config.json), which its sign-in command does for you.
A plugin fetches and schedules. It never writes to the vault itself: every change still goes through the rule in decisions.py."""
from __future__ import annotations
import json, logging
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Callable

from . import paths
from .rawio import write_atomic
from .settings import load_settings

GROUP = "gardener.plugins"
log = logging.getLogger("gardener")


@dataclass
class Plugin:
    name: str
    help: str = ""                                                  # one line, shown by `gardener --help`
    workflows: list = field(default_factory=list)
    read_activities: list = field(default_factory=list)             # run on the read queue
    llm_activities: list = field(default_factory=list)              # anything that calls an outside service
    commands: dict[str, Callable] = field(default_factory=dict)     # name -> main(argv), run as `gardener <name> ...`
    schedules: dict[str, Callable] = field(default_factory=dict)    # id -> build(vault, home, paused) -> temporalio Schedule
    checks: Callable | None = None                                  # checks(home) -> list[preflight.Check]
    sources: dict = field(default_factory=dict)                     # name -> importing.Source


def installed() -> dict:
    """{name: entry point} of every installed plugin, whether or not it is turned on."""
    return {e.name: e for e in entry_points(group=GROUP)}


def configured(home: str | None = None) -> list[str]:
    try:
        return list(load_settings(home or paths.HOME).get("plugins", []))
    except (OSError, ValueError):   # an unreadable config is reported by the commands that need it
        return []


def load_report(home: str | None = None) -> tuple[list[Plugin], dict[str, str]]:
    """(the plugins turned on for this vault, {name: what is wrong} for those that cannot be used). Never raises: a broken
    plugin must not stop the core jobs."""
    found, loaded, problems = installed(), [], {}
    for name in configured(home):
        if name not in found:
            problems[name] = "listed in config.json but not installed"
            continue
        try:
            plugin = found[name].load()
            if not isinstance(plugin, Plugin):
                raise TypeError("the entry point is not a gardener.plugins.Plugin")
            loaded.append(plugin)
        except Exception as e:
            problems[name] = f"could not be loaded ({type(e).__name__}: {e})"
    return loaded, problems


def load(home: str | None = None) -> list[Plugin]:
    loaded, problems = load_report(home)
    for name, why in problems.items():
        log.warning("plugin %s: %s", name, why)
    return loaded


def schedules(home: str | None = None) -> dict[str, Callable]:
    """{schedule id: build(vault, home, paused)} of every plugin turned on: its own, and an import schedule per source."""
    out: dict[str, Callable] = {}
    for p in load(home):
        out |= p.schedules
        for name, source in p.sources.items():
            from .import_cli import build_schedule, schedule_id   # late: it imports the workflows
            out[schedule_id(name)] = (lambda vault, home, paused, name=name, source=source:
                                      build_schedule(name, vault, home, paused or not source.ready()))
    return out


def set_enabled(name: str, on: bool, home: str | None = None) -> None:
    """Add or remove `name` in config.json's `plugins`, leaving every other setting as it is."""
    f = Path(home or paths.HOME).expanduser() / "config.json"
    conf = json.loads(f.read_text()) if f.exists() else {}
    names = [n for n in conf.get("plugins", []) if n != name] + ([name] if on else [])
    f.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(f, (json.dumps({**conf, "plugins": names}, indent=2) + "\n").encode())
