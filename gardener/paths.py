"""Where Gardener keeps its files, and which vault to use when none is given.

  GARDENER_HOME   state directory (index, decisions, snapshots, logs, config.json); default ~/.gardener
  GARDENER_VAULT  the vault; else the `vault` key of <home>/config.json (written by `gardener init`)

<home>/anthropic_api_key, if present, holds the Anthropic API key."""
from __future__ import annotations
import argparse, json, os
from pathlib import Path

HOME = os.environ.get("GARDENER_HOME", "~/.gardener")
STATE = f"{HOME}/state.db"

# Gardener runs its own Temporal server, on its own ports, so that it never uses one that is there for something else.
TEMPORAL_PORT, TEMPORAL_UI_PORT = 7234, 8234
TEMPORAL_UI = f"http://localhost:{TEMPORAL_UI_PORT}"


def temporal_address() -> str:
    return os.environ.get("TEMPORAL_ADDRESS") or f"localhost:{TEMPORAL_PORT}"


def temporal_server_args(db: Path) -> list[str]:
    """`temporal ...` arguments for Gardener's server: this computer only, and nothing fetched from the internet."""
    return ["server", "start-dev", "--db-filename", str(db), "--ip", "127.0.0.1", "--port", str(TEMPORAL_PORT),
            "--ui-port", str(TEMPORAL_UI_PORT), "--ui-disable-news-fetch"]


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


def anthropic_auth() -> dict[str, str]:
    """Keyword arguments for `anthropic.Anthropic()`. A background service inherits no shell environment, so the key can also live in
    <home>/anthropic_api_key. ANTHROPIC_API_KEY wins; with neither, the SDK finds an `ant auth login` profile itself."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return {}
    try:
        key = (home() / "anthropic_api_key").read_text().strip()
    except FileNotFoundError:
        return {}
    return {"api_key": key} if key else {}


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
