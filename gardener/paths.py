"""Where Gardener keeps its files, and which vault to use when none is given.

  GARDENER_HOME   state directory (index, decisions, snapshots, logs, config.json); default ~/.gardener
  GARDENER_VAULT  the vault; else the `vault` key of <home>/config.json (written by `gardener init`)"""
from __future__ import annotations
import json, os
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


def vault_arg(ap, name: str = "--vault", **kw) -> None:
    """Add --vault to an argparse parser: optional when a default vault is known, required (with a hint) otherwise."""
    d = vault_default()
    ap.add_argument(name, default=d, required=d is None, help="your vault; default: $GARDENER_VAULT or `vault` in config.json (set by `gardener init`)", **kw)


secure_home()   # every command and service imports this module
