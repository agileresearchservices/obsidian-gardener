"""Undo one applied batch from the local snapshot repo.

  python -m gardener.undo --list [--limit 10]            recent batches: sha, time, files changed
  python -m gardener.undo <sha>                          show what undoing that batch would do (nothing is changed)
  python -m gardener.undo <sha> --apply                  do it

<sha> is an "after batch N" snapshot (see --list). The batch's changes are reversed file by file against the "before batch N" snapshot
that precedes it: a file is restored only if it is still exactly as the batch left it, so anything you edited since is left alone
and reported. A snapshot is taken first, so the undo itself can be undone."""
from __future__ import annotations
import argparse, os, subprocess, sys
from pathlib import Path
from .snapshot import snapshot_or_zip


def _git(git_dir: str, *args: str, text: bool = True) -> str | bytes:
    r = subprocess.run(["git", "--git-dir", git_dir, "-c", "core.quotepath=off", *args], check=True, capture_output=True)
    return r.stdout.decode().strip() if text else r.stdout


def batches(git_dir: str, limit: int = 10) -> list[tuple[str, str, str]]:
    """(sha, iso time, label) of recent 'after batch N' snapshots, newest first."""
    out = _git(git_dir, "log", "--format=%H%x09%aI%x09%s", "-n", "400")
    rows = [tuple(line.split("\t", 2)) for line in str(out).splitlines() if "\tafter batch" in line]
    return rows[:limit]


def changes(git_dir: str, sha: str) -> list[tuple[str, str]]:
    """[(status A|M|D, path)] between the 'before' snapshot (the parent) and the 'after' snapshot `sha`."""
    label = str(_git(git_dir, "log", "-1", "--format=%s", sha))
    if not label.startswith("after batch"):
        raise ValueError(f"{sha[:10]} is '{label}', not an 'after batch N' snapshot (see --list)")
    parent_label = str(_git(git_dir, "log", "-1", "--format=%s", sha + "^"))
    if not parent_label.startswith("before batch"):
        raise ValueError(f"the snapshot before {sha[:10]} is '{parent_label}', not 'before batch N': refusing to guess")
    raw = str(_git(git_dir, "diff", "--name-status", "--no-renames", "-z", sha + "^", sha, text=True)).split("\0")
    return [(raw[i], raw[i + 1]) for i in range(0, len(raw) - 1, 2) if raw[i]]


def _blob(git_dir: str, rev: str, path: str) -> bytes:
    return _git(git_dir, "show", f"{rev}:{path}", text=False)


def undo(vault: str, git_dir: str, sha: str, apply: bool = False) -> list[str]:
    """Report (and with apply=True perform) the reversal. Returns one line per file."""
    sha = str(_git(git_dir, "rev-parse", sha))
    root = Path(vault).resolve()
    plan: list[tuple[str, str, str]] = []
    lines: list[str] = []
    for status, path in changes(git_dir, sha):
        dest = (root / path).resolve()
        if root not in dest.parents:
            lines.append(f"skip {path}: outside the vault")
            continue
        after = None if status == "D" else _blob(git_dir, sha, path)
        now = dest.read_bytes() if dest.is_file() else None
        if now != after:
            lines.append(f"skip {path}: changed since the batch (left alone)")
            continue
        plan.append((status, path, "delete" if status == "A" else "restore"))
        lines.append(f"{'delete' if status == 'A' else 'restore'} {path}")
    if apply and plan:
        snapshot_or_zip(git_dir, vault, f"before undo of {sha[:10]}")
        for status, path, what in plan:
            dest = root / path
            if what == "delete":
                dest.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(_blob(git_dir, sha + "^", path))
        snapshot_or_zip(git_dir, vault, f"after undo of {sha[:10]}")
    return lines


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sha", nargs="?")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--vault", default="~/Temporal")
    ap.add_argument("--home", default="~/.gardener")
    a = ap.parse_args(argv)
    git_dir = str(Path(a.home).expanduser() / "snapshots.git")
    if a.list or not a.sha:
        for sha, when, label in batches(git_dir, a.limit):
            files = changes(git_dir, sha)
            print(f"{sha[:10]}  {when}  {label}  {len(files)} file(s): " + ", ".join(p for _, p in files[:3]) + (" ..." if len(files) > 3 else ""))
        return
    lines = undo(str(Path(a.vault).expanduser()), git_dir, a.sha, a.apply)
    print("\n".join(lines) or "nothing to undo")
    if lines and not a.apply:
        print("(dry run: add --apply to do it)")


if __name__ == "__main__":
    main(sys.argv[1:])
