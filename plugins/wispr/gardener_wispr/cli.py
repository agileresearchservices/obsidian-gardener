"""gardener wispr login | list [--since DATE] | status"""
from __future__ import annotations
import argparse, asyncio, sys, time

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
    renews = "renews by itself" if tokens.get("refresh_token") else "cannot renew: you will have to sign in again"
    return True, f"signed in; access token {_when(saved.get('expires_at'))}; {renews}"


def checks(home: str) -> list[Check]:
    ok, detail = status(wispr.TokenFile())
    return [Check("plugin:wispr", OK if ok else FAIL, detail)]


async def _list(since: str) -> None:
    async with wispr.session() as c:
        found = await wispr.meetings(c, since)
    for m in found:
        flags = "" if m.get("finalized") else " (not final yet)"
        print(f"{(m.get('start') or '')[:10]}  {m.get('id')}  {m.get('title') or '(untitled)'}{flags}")
    print(f"{len(found)} meeting(s)")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener wispr", description="Wispr Flow meetings")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="sign in through your browser")
    ls = sub.add_parser("list", help="your meetings")
    ls.add_argument("--since", default="", help="only meetings from this date, e.g. 2026-11-01")
    sub.add_parser("status", help="whether the sign-in is still good (no network)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "login":
            print(f"Signed in. {asyncio.run(wispr.login())} meeting(s) visible.")
        elif a.cmd == "list":
            asyncio.run(_list(a.since))
        ok, detail = status(wispr.TokenFile())
        print(detail)
        return 0 if ok else 1
    except wispr.WisprError as e:
        print(e, file=sys.stderr)
        return 1
    except OSError as e:
        print(f"could not listen on 127.0.0.1:{wispr.PORT} or reach Wispr: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":   # `python -m gardener_wispr.cli login` works before the plugin is turned on
    sys.exit(main(sys.argv[1:]))
