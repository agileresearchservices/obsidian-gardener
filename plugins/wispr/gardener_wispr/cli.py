"""gardener wispr login | logout"""
from __future__ import annotations
import argparse, asyncio, sys, time
from pathlib import Path

from gardener import paths, plugins
from gardener.decisions import DecisionStore
from gardener.import_cli import blocked, install_schedule, remove_schedule, start_bulk
from gardener.preflight import FAIL, OK, Check

from . import client as wispr


def _when(seconds: float | None) -> str:
    if not seconds:
        return "no expiry given"
    left = seconds - time.time()
    return f"expires in {left / 60:.0f} min" if left > 0 else "expired; refreshed on next use"


def status(storage: wispr.TokenFile) -> tuple[bool, str]:
    saved = storage.read()
    tokens = saved.get("tokens")
    if not tokens:
        return False, wispr.SIGN_IN
    expires = saved.get("expires_at")
    if expires and expires < time.time() and not tokens.get("refresh_token"):
        return False, f"sign-in expired and cannot renew. {wispr.SIGN_IN}"
    renews = "renews by itself" if tokens.get("refresh_token") else "cannot renew: you will have to sign in again"
    return True, f"signed in; access token {_when(saved.get('expires_at'))}; {renews}"


def checks(home: str) -> list[Check]:
    ok, detail = status(wispr.TokenFile())
    if ok and (why := blocked(home)):
        ok, detail = False, why
    return [Check("plugin:wispr", OK if ok else FAIL, detail)]


def turn_on(history: bool = True) -> None:
    """Signing in is how you opt in: switch the plugin on and schedule the import. Safe to repeat."""
    plugins.set_enabled("wispr", True)
    vault = paths.vault_default()
    try:
        if not vault:
            raise RuntimeError("no vault configured: run `gardener init` first")
        print(f"New meetings will be imported: {asyncio.run(install_schedule('wispr', vault, str(paths.home())))}.")
        if history:
            print(f"Your history: {asyncio.run(start_bulk('wispr', vault, str(paths.home())))}.")
    except Exception as e:  # signed in either way; the schedule can come later
        print(f"Not scheduled yet ({e}). Start Gardener, then run `gardener schedule install`.")


def turn_off() -> None:
    plugins.set_enabled("wispr", False)
    wispr.TokenFile().clear()
    try:
        print(f"Signed out, plugin off, {asyncio.run(remove_schedule('wispr'))}. Imported notes stay in your vault.")
    except Exception as e:
        print(f"Signed out and plugin off. The schedule could not be removed ({e}): run `gardener wispr logout` again once Temporal is up.")


def _imported_before() -> bool:
    if not Path(paths.home() / "state.db").exists():
        return False
    store = DecisionStore(str(paths.home() / "state.db"))
    try:
        return bool(store.imported("wispr"))
    finally:
        store.close()


def _wants_history() -> bool:
    if _imported_before():   # signing in again: the history is already there
        return False
    if not sys.stdin.isatty():
        return True
    return input("Import all your past meetings too? (No = recent and new ones only) [Y/n]: ").strip().lower() not in ("n", "no")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener wispr", description="Wispr Flow meetings")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="sign in through your browser, and turn the import on")
    sub.add_parser("logout", help="sign out and turn the import off")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "logout":
            turn_off()
            return 0
        print(f"Signed in. {asyncio.run(wispr.login())} meeting(s) visible.")
        turn_on(history=_wants_history())
        ok, detail = status(wispr.TokenFile())
        print(detail)
        return 0 if ok else 1
    except wispr.WisprError as e:
        print(e, file=sys.stderr)
        return 1
    except OSError as e:
        print(f"could not listen on 127.0.0.1:{wispr.PORT} or reach Wispr: {e}", file=sys.stderr)
        return 1
