"""Where Gardener keeps its files, and which vault to use when none is given.

  GARDENER_HOME   state directory (index, decisions, snapshots, logs, config.json); default ~/.gardener
  GARDENER_VAULT  the vault; else the `vault` key of <home>/config.json (written by `gardener init`)"""
from __future__ import annotations
import argparse, json, os
from pathlib import Path

HOME = os.environ.get("GARDENER_HOME", "~/.gardener")
STATE = f"{HOME}/state.db"


def home() -> Path:
    return Path(HOME).expanduser()


def secure_home(create: bool = False) -> None:
    """The home folder holds a full-text index, snapshots of the whole vault and the run history: only its owner may look inside.
    (Restricting the folder, not the umask, leaves the permissions of notes written to the vault alone.)"""
    d = home()
    try:
        if create:
            d.mkdir(parents=True, exist_ok=True)
        if d.is_dir() and d.resolve() not in (Path.home().resolve(), Path(d.anchor)):
            d.chmod(0o700)
    except OSError:
        pass   # someone else's folder (a shared GARDENER_HOME): leave it


def vault_default() -> str | None:
    """The vault when --vault is not given: the environment, then config.json. None if neither says."""
    if os.environ.get("GARDENER_VAULT"):
        return os.environ["GARDENER_VAULT"]
    f = home() / "config.json"
    try:
        return json.loads(f.read_text()).get("vault") or None
    except (OSError, ValueError):
        return None


def _vault(value: str) -> str:
    if not value:
        raise argparse.ArgumentTypeError("no vault configured: run `gardener init --vault <path to your vault>`, or pass --vault")
    return value


def vault_arg(ap, name: str = "--vault", **kw) -> None:
    """Add --vault to an argparse parser, defaulting to the configured vault; without one the error says what to do.
    (argparse runs `type` on a string default, so an empty default is what triggers the message.)"""
    kw.setdefault("type", _vault)
    ap.add_argument(name, default=vault_default() or "", help="your vault; default: $GARDENER_VAULT or `vault` in config.json (set by `gardener init`)", **kw)


secure_home()   # every command and service imports this module
