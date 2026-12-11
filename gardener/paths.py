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
