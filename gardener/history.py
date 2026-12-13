"""What Gardener did, and what it left alone.
  gardener history log [--since 7d] [--all]       what was applied (--all adds what was skipped), per note
  gardener history summary [--since 7d]           counts of the same
  gardener history why <key-or-note-path>         everything recorded about a proposal: evidence, score, reason
  gardener history stats                          applied / skipped / undone per action
  gardener history skipped [--limit N]            what was not applied, and why
  gardener history release <key-or-exact-scope> [--dry-run]   forget an undo or skip so it can be proposed again (e.g. add_tag|tag:ai)
All take --state <path> (default ~/.gardener/state.db). To reverse a change: `gardener undo`."""
import json, sys, time
from .decisions import DecisionStore, summary_text
from . import paths


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _conf(c) -> str:
    return f"{c:.2f}" if c is not None else "-"


def _option(argv: list[str], name: str, default: str) -> tuple[str, list[str]]:
    if name not in argv:
        return default, argv
    i = argv.index(name)
    return argv[i + 1], argv[:i] + argv[i + 2:]


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd not in ("log", "summary", "why", "stats", "skipped", "release"):
        print(__doc__)
        return 2
    path, rest = _option(rest, "--state", paths.STATE)
    store = DecisionStore(path)
    try:
        if cmd == "stats":
            print(f"{'action':<16}{'applied':>8}{'skipped':>9}{'undone':>8}{'min conf':>10}")
            for action, applied, skipped, undone, low in store.stats():
                print(f"{action:<16}{applied or 0:>8}{skipped or 0:>9}{undone or 0:>8}{_conf(low):>10}")
        elif cmd == "why":
            rows = store.why(" ".join(rest))
            if not rows:
                print("nothing recorded for that key or note")
            for r in rows:
                print(f"{_when(r['ts'])}  {r['decision']:<14}{r['action']:<16}conf {_conf(r['confidence'])}  {r['key']}")
                if r["reason"]:
                    print(f"    reason: {r['reason']}")
                if r["evidence"]:
                    print(f"    evidence: {json.dumps(r['evidence'], sort_keys=True)}")
                if r["scopes"]:
                    print(f"    scopes: {', '.join(r['scopes'])}")
        elif cmd in ("log", "summary"):
            since, rest = _option(rest, "--since", "7d")
            days = float(since.rstrip("dD") or 7)
            cutoff = time.time() - days * 86400
            if cmd == "summary":
                print(summary_text(store.summary(cutoff), int(days)) or f"nothing in the last {int(days)} days")
            else:
                kinds = ("auto", "approved", "would_auto", "undone") + (("suppressed", "would_suppress") if "--all" in rest else ())
                rows = store.audit(cutoff, kinds)
                names = {"auto": "applied", "approved": "applied", "would_auto": "would apply", "suppressed": "skipped", "would_suppress": "would skip"}
                for ts, decision, action, target, conf, key in rows:
                    print(f"{_when(ts)}  {names.get(decision, decision):<12}{action:<16}{_conf(conf):>5}  {target or key}")
                print(f"{len(rows)} item(s) in the last {int(days)} days" if rows else f"nothing in the last {int(days)} days")
        elif cmd == "release":
            dry = "--dry-run" in rest
            try:
                n = store.release(" ".join(a for a in rest if a != "--dry-run"), dry_run=dry)
                print(f"would release {n} row(s)" if dry else f"released {n} row(s); they may be proposed again")
            except ValueError as e:
                print(e)
                return 2
        else:
            limit, rest = _option(rest, "--limit", "50")
            rows = store.suppressed(int(limit))
            for key, action, reason, conf, ts in rows:
                print(f"{_when(ts)}  {action:<16}{_conf(conf):>5}  {key}\n      {reason}")
            print(f"{len(rows)} skipped" if rows else "nothing skipped")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
