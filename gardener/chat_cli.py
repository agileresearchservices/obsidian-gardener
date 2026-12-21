"""gardener chat prune [--days 90] [--yes]: delete old chat transcripts and staged diffs (shows what would go unless --yes).
These files hold note text the model read, so they should not pile up forever. Your vault is never touched."""
from __future__ import annotations
import argparse
from . import chat_store, paths


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener chat", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prune", help="delete conversations not used for a while")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--yes", action="store_true", help="really delete (default: only list)")
    a = ap.parse_args(argv)
    if a.days < 1:
        ap.error("--days must be at least 1")
    ids = chat_store.prune(paths.HOME, a.days, apply=a.yes)
    if not ids:
        print(f"no conversations older than {a.days} days")
    else:
        print(f"{'deleted' if a.yes else 'would delete'} {len(ids)} conversation(s) not used for {a.days} days" + ("" if a.yes else ": run again with --yes"))
    return 0
