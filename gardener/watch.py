"""Event-driven reorg: notice a new loose note (vault root or an inbox folder) and trigger the gardener-reorg schedule.

Polls the vault cheaply (no file-watching dependency), waits until a new note has been quiet for a while so a half-typed
note isn't triaged, then fires the schedule's own action once with overlap policy BUFFER_ONE, so a trigger that lands while
an earlier reorg run waits for approval is queued rather than dropped. A note counts as handled only once Temporal accepted
the trigger; failures retry with backoff. The first run only records what is there."""
from __future__ import annotations
import argparse, asyncio, json, os, sys, tempfile, time
from pathlib import Path

SCHEDULE_ID = "gardener-reorg"


def loose_notes(vault: str, inbox_folders: list[str], ignore: tuple[str, ...], rules_note: str = "Folder Rules.md") -> dict[str, float]:
    """Vault-relative paths of notes that reorg may triage (vault root, or under an inbox folder) mapped to their mtime.
    Walks with pruning, so ignored folders (.git, .obsidian, archive...) and non-inbox folders are never entered."""
    root, inbox, skip = Path(vault), {f.lower() for f in inbox_folders}, {i.lower() for i in ignore}
    out: dict[str, float] = {}
    for dirpath, dirs, files in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir.parts:                          # below the root: only descend into inbox folders
            if rel_dir.parts[0].lower() not in inbox:
                dirs[:] = []
                continue
        dirs[:] = [d for d in dirs if d.lower() not in skip and (rel_dir.parts or d.lower() in inbox)]
        for name in files:
            if not name.endswith(".md"):
                continue
            rel = (rel_dir / name).as_posix()
            if rel == rules_note:
                continue
            try:
                out[rel] = (Path(dirpath) / name).stat().st_mtime
            except OSError:                        # deleted or locked mid-walk: pick it up next poll
                continue
    return out


def due(current: dict[str, float], seen: set[str], now: float, quiet_seconds: float) -> tuple[list[str], set[str]]:
    """(notes new and quiet long enough to act on, new seen set). Notes that left the loose set are forgotten, so a note
    that comes back is treated as new."""
    ready = sorted(p for p, m in current.items() if p not in seen and now - m >= quiet_seconds)
    return ready, (seen & set(current)) | set(ready)


async def trigger(address: str) -> None:
    from temporalio.client import Client, ScheduleOverlapPolicy
    client = await Client.connect(address)
    await client.get_schedule_handle(SCHEDULE_ID).trigger(overlap=ScheduleOverlapPolicy.BUFFER_ONE)


def save_state(path: Path, seen: set[str]) -> None:
    """Atomic write (temp file + rename), creating the state directory if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".watch-")
    with os.fdopen(fd, "w") as f:
        json.dump({"seen": sorted(seen)}, f)
    os.replace(tmp, path)


def backoff(poll: float, failures: int) -> float:
    """Seconds to wait after `failures` consecutive errors: the poll interval, doubling, capped at 10 minutes."""
    return min(poll * (2 ** max(failures - 1, 0)), 600.0)


async def main(argv: list[str]) -> int:
    from .models import DriftConfig
    from .settings import load_settings
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vault", required=True)
    ap.add_argument("--home", default="~/.gardener")
    ap.add_argument("--rules-note", default="Folder Rules.md", help="the reorg rules note (never counted as a loose note)")
    ap.add_argument("--poll", type=float, default=30)
    ap.add_argument("--quiet", type=float, default=120, help="seconds a new note must be unchanged before acting")
    a = ap.parse_args(argv)
    home, vault = Path(a.home).expanduser(), str(Path(a.vault).expanduser())
    base = DriftConfig()
    state, address = home / "watch.json", os.getenv("TEMPORAL_ADDRESS", "localhost:7233")
    seen = set(json.loads(state.read_text())["seen"]) if state.exists() else None
    print(f"watching {vault} (inbox folders {load_settings(home).get('inbox_folders', base.inbox_folders)}, quiet {a.quiet:.0f}s)", flush=True)
    failures = 0
    while True:
        try:
            if not Path(vault).is_dir():           # unmounted or mistyped: do nothing, and never baseline an empty vault
                raise FileNotFoundError(f"vault not found: {vault}")
            inbox = load_settings(home).get("inbox_folders", base.inbox_folders)  # re-read each poll: config edits apply at once
            cur = loose_notes(vault, inbox, tuple(base.ignore_dirs), a.rules_note)
            if seen is None:                       # first run: remember what is already there, trigger nothing
                seen = set(cur)
                save_state(state, seen)
            else:
                ready, new_seen = due(cur, seen, time.time(), a.quiet)
                if ready:
                    await trigger(address)         # raises on failure: notes stay unseen and are retried
                    print(f"new loose note(s) {ready}: triggered {SCHEDULE_ID}", flush=True)
                if new_seen != seen:
                    seen = new_seen
                    save_state(state, seen)
            failures = 0
        except Exception as e:  # noqa: BLE001 - keep watching; launchd would only restart us into the same state
            failures += 1
            print(f"watch error: {e}", file=sys.stderr, flush=True)
        await asyncio.sleep(backoff(a.poll, failures))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
