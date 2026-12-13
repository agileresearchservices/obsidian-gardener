"""Undo one applied batch from the local snapshot repo.

  python -m gardener.undo --list [--limit 10]            recent batches: sha, time, files changed
  python -m gardener.undo <sha>                          show what undoing that batch would do (nothing is changed)
  python -m gardener.undo <sha> --apply                  do it

<sha> is an "after batch N" snapshot (see --list). The batch's changes are reversed file by file against the "before batch N" snapshot
that precedes it: a file is restored only if it is still exactly as the batch left it, so anything you edited since is left alone
and reported. A moved note and its old place count as one: both go back or neither does, and links follow the note. A snapshot is taken first, so the undo itself can be undone.
What is reversed is remembered and never proposed again (`gardener history release` forgets that)."""
from __future__ import annotations
import argparse, subprocess, sys
from pathlib import Path, PurePosixPath
from .applier import public, relink, rewrite_links
from .decisions import DecisionStore
from .paths_guard import safe_path
from .rawio import SkipFile, decode, encode, write_atomic
from .settings import load_settings
from .snapshot import snapshot_or_zip, vault_lock
from .paths import HOME, vault_arg


def _git(git_dir: str, *args: str, text: bool = True) -> str | bytes:
    r = subprocess.run(["git", "--git-dir", git_dir, "-c", "core.quotepath=off", *args], check=True, capture_output=True)
    return r.stdout.decode().strip() if text else r.stdout


def _subject(git_dir: str, rev: str) -> str:
    return str(_git(git_dir, "log", "-1", "--format=%s", rev))


def batches(git_dir: str, limit: int = 10) -> list[tuple[str, str, str]]:
    """(sha, iso time, label) of recent 'after batch N' snapshots that changed something, newest first. A retried attempt can
    leave a repeat of a label, or a before/after pair with nothing between them: neither is a batch to undo."""
    if not (Path(git_dir) / "HEAD").exists():
        return []   # nothing has been applied yet: there is no snapshot repo
    try:
        out = _git(git_dir, "log", "--format=%H%x09%aI%x09%s%x09%T", "-n", "400")
    except subprocess.CalledProcessError:
        return []   # a repo with no commit yet (every snapshot so far fell back to a zip)
    rows = [tuple(line.split("\t")) for line in str(out).splitlines()]
    return [(sha, when, label) for i, (sha, when, label, tree) in enumerate(rows)
            if label.startswith("after batch") and (i + 1 == len(rows) or (rows[i + 1][2] != label and rows[i + 1][3] != tree))][:limit]


def _pair(git_dir: str, sha: str) -> tuple[str, str]:
    """(before, after) snapshots of the batch `sha` belongs to."""
    label = _subject(git_dir, sha)
    if not label.startswith("after batch"):
        raise ValueError(f"{sha[:10]} is '{label}', not an 'after batch N' snapshot (see --list)")
    parent = str(_git(git_dir, "rev-parse", sha + "^"))
    while _subject(git_dir, parent) == label:
        sha, parent = parent, str(_git(git_dir, "rev-parse", parent + "^"))
    want = label.replace("after", "before", 1)
    if _subject(git_dir, parent) != want:
        raise ValueError(f"the snapshot before {sha[:10]} is '{_subject(git_dir, parent)}', not '{want}': refusing to guess")
    return parent, sha


def changes(git_dir: str, sha: str) -> list[tuple[str, str]]:
    """[(status A|M|D, path)] between the batch's 'before' and 'after' snapshots."""
    before, after = _pair(git_dir, sha)
    raw = str(_git(git_dir, "diff", "--name-status", "--no-renames", "-z", before, after)).split("\0")
    return [(raw[i], raw[i + 1]) for i in range(0, len(raw) - 1, 2) if raw[i]]


def _blob(git_dir: str, rev: str, path: str) -> bytes:
    return _git(git_dir, "show", f"{rev}:{path}", text=False)


def _keep_links(data: bytes, stayed: list[tuple[str, str]]) -> bytes:
    """`data` with links still pointing at notes whose move is not being reversed."""
    try:
        tf = decode(data)
    except SkipFile:
        return data
    text = tf.text
    for old, new in stayed:
        text = rewrite_links(text, old, new)
    return data if text == tf.text else encode(tf, text)


def undo(vault: str, git_dir: str, sha: str, apply: bool = False, state_path: str = "", private: tuple[str, ...] = ()) -> list[str]:
    """Report (and with apply=True perform) the reversal. Returns one line per file or move."""
    if not apply:
        return _undo(vault, git_dir, sha, apply)
    told: list[bool] = []

    def waiting() -> None:
        if not told:
            told.append(True)
            print("waiting for an apply in progress to finish...", flush=True)

    with vault_lock(git_dir, waiting):   # never while a batch is being applied
        return _undo(vault, git_dir, sha, apply, state_path, private)


def _undo(vault: str, git_dir: str, sha: str, apply: bool, state_path: str = "", private: tuple[str, ...] = ()) -> list[str]:
    sha = str(_git(git_dir, "rev-parse", sha))
    before, after = _pair(git_dir, sha)
    root = Path(vault).resolve()
    diff = changes(git_dir, after)

    def now(path: str) -> bytes | None:
        dest = safe_path(vault, path)
        return dest.read_bytes() if dest is not None and dest.is_file() else None

    # the applier only ever removes a note by moving it, and a move keeps the file name
    gone = {PurePosixPath(p).name: p for s, p in diff if s == "D"}
    moves = {p: gone[PurePosixPath(p).name] for s, p in diff if s == "A" and PurePosixPath(p).name in gone}   # new: old
    back: list[tuple[str, str]] = []     # (old, new) moves to reverse
    stayed: list[tuple[str, str]] = []   # (old, new) moves left as they are
    plan: list[tuple[str, bytes | None]] = []   # path: content to write, or None to delete
    lines: list[str] = []
    for new, old in moves.items():
        old_path = safe_path(vault, old)
        if old_path is not None and not old_path.exists() and now(new) == _blob(git_dir, after, new):
            back.append((old, new))
            plan += [(old, _blob(git_dir, before, old)), (new, None)]
            lines.append(f"move back {new} -> {old}")
        else:
            if now(new) is not None:
                stayed.append((old, new))
            lines.append(f"skip move {old} -> {new}: changed since the batch (left alone)")
    for status, path in diff:
        if path in moves or (status == "D" and path in moves.values()):
            continue
        if safe_path(vault, path) is None:
            lines.append(f"skip {path}: outside the vault or behind a symlink")
        elif now(path) != (None if status == "D" else _blob(git_dir, after, path)):
            lines.append(f"skip {path}: changed since the batch (left alone)")
        elif status == "A":
            plan.append((path, None))
            lines.append(f"delete {path}")
        else:
            data = _keep_links(_blob(git_dir, before, path), stayed)
            if data != now(path):
                plan.append((path, data))
                lines.append(f"restore {path}")
    if apply and plan:
        snapshot_or_zip(git_dir, vault, f"before undo of {after[:10]}")
        for path, data in sorted(plan, key=lambda item: item[1] is None):   # write everything before deleting anything
            dest = root / path
            if data is None:
                dest.unlink(missing_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(dest, data)
        notes = [m for m in root.rglob("*.md") if not {".obsidian", ".git", ".trash"} & set(m.relative_to(root).parts)]
        notes = [m for m in public(root, notes, private) if safe_path(vault, m.relative_to(root).as_posix()) is not None]
        for old, new in back:   # links in notes edited or written since the batch follow the note back too
            relink(root, new, old, notes)
        snapshot_or_zip(git_dir, vault, f"after undo of {after[:10]}")
        if state_path:   # still under the lock, so a run waiting to apply sees it and does not redo what was just undone
            store = DecisionStore(state_path)
            try:
                if not store.record_undone(_subject(git_dir, before), [path for path, _ in plan]):
                    lines.append("note: there is no record of what this batch was (applied by an earlier version), so it may be applied again")
            finally:
                store.close()
    return lines


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sha", nargs="?")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--apply", action="store_true")
    vault_arg(ap, type=str)   # only undoing needs one, not --list
    ap.add_argument("--home", default=HOME)
    a = ap.parse_args(argv)
    git_dir = str(Path(a.home).expanduser() / "snapshots.git")
    if a.list or not a.sha:
        found = batches(git_dir, a.limit)
        if not found:
            print("no batches applied yet: nothing to undo")
        for sha, when, label in found:
            files = changes(git_dir, sha)
            print(f"{sha[:10]}  {when}  {label}  {len(files)} file(s): " + ", ".join(p for _, p in files[:3]) + (" ..." if len(files) > 3 else ""))
        return
    if not a.vault:
        ap.error("no vault configured: run `gardener init --vault <path to your vault>`, or pass --vault")
    try:
        lines = undo(str(Path(a.vault).expanduser()), git_dir, a.sha, a.apply, str(Path(a.home).expanduser() / "state.db"),
                     tuple(load_settings(a.home).get("no_llm_folders", [])))
    except ValueError as e:
        sys.exit(str(e))
    except subprocess.CalledProcessError:
        sys.exit(f"no snapshot {a.sha!r}: `gardener undo --list` shows the batches")
    print("\n".join(lines) or "nothing to undo")
    if lines and not a.apply:
        print("(dry run: add --apply to do it)")


if __name__ == "__main__":
    main(sys.argv[1:])
