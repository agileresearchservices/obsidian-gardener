"""Event-driven reorg: notice a new loose note (vault root or an inbox folder) and trigger the gardener-reorg schedule.

Polls the vault cheaply (no file-watching dependency), waits until a new note has been quiet for a while so a half-typed
note isn't triaged, then fires the schedule's own action once. Overlap policy SKIP still applies: while an earlier reorg
run waits for approval a trigger is skipped, and the daily schedule is the backstop. The first run only records what is there."""
from __future__ import annotations
import argparse, asyncio, json, os, sys, time
from pathlib import Path, PurePosixPath

SCHEDULE_ID = "gardener-reorg"


def loose_notes(vault: str, inbox_folders: list[str], ignore: tuple[str, ...], rules_note: str = "Folder Rules.md") -> dict[str, float]:
    """Vault-relative paths of notes that reorg may triage (vault root, or under an inbox folder) mapped to their mtime."""
    root, inbox, skip = Path(vault), {f.lower() for f in inbox_folders}, {i.lower() for i in ignore}
    out: dict[str, float] = {}
    for md in root.rglob("*.md"):
        rel = md.relative_to(root)
        parts = rel.parts
        if any(p.lower() in skip for p in parts) or rel.as_posix() == rules_note:
            continue
        if len(parts) == 1 or parts[0].lower() in inbox:
            out[PurePosixPath(*parts).as_posix()] = md.stat().st_mtime
    return out


def due(current: dict[str, float], seen: set[str], now: float, quiet_seconds: float) -> tuple[list[str], set[str]]:
    """(notes new and quiet long enough to act on, new seen set). Notes that left the loose set are forgotten, so a note
    that comes back is treated as new."""
    ready = sorted(p for p, m in current.items() if p not in seen and now - m >= quiet_seconds)
    return ready, (seen & set(current)) | set(ready)


async def trigger(address: str) -> None:
    from temporalio.client import Client
    client = await Client.connect(address)
    await client.get_schedule_handle(SCHEDULE_ID).trigger()


async def main(argv: list[str]) -> int:
    from .models import DriftConfig
    from .run import load_config
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vault", required=True)
    ap.add_argument("--home", default="~/.gardener")
    ap.add_argument("--poll", type=float, default=30)
    ap.add_argument("--quiet", type=float, default=120, help="seconds a new note must be unchanged before acting")
    a = ap.parse_args(argv)
    home = Path(a.home).expanduser()
    conf, base = load_config(home), DriftConfig()
    inbox = conf.get("inbox_folders", base.inbox_folders)
    state, address = home / "watch.json", os.getenv("TEMPORAL_ADDRESS", "localhost:7233")
    seen = set(json.loads(state.read_text())["seen"]) if state.exists() else None
    print(f"watching {a.vault} (inbox folders {inbox}, quiet {a.quiet:.0f}s)", flush=True)
    while True:
        try:
            cur = loose_notes(a.vault, inbox, tuple(base.ignore_dirs))
            if seen is None:                       # first run: remember what is already there, trigger nothing
                seen = set(cur)
                state.write_text(json.dumps({"seen": sorted(seen)}))
            else:
                ready, new_seen = due(cur, seen, time.time(), a.quiet)
                if ready:
                    await trigger(address)
                    print(f"new loose note(s) {ready}: triggered {SCHEDULE_ID}", flush=True)
                if new_seen != seen:
                    seen = new_seen
                    state.write_text(json.dumps({"seen": sorted(seen)}))
        except Exception as e:  # noqa: BLE001 - keep watching; launchd would only restart us into the same state
            print(f"watch error: {e}", file=sys.stderr, flush=True)
        await asyncio.sleep(a.poll)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
