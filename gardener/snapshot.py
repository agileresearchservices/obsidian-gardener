"""Local-only git snapshots. Repo lives outside the vault (separate git-dir), no remote."""
from __future__ import annotations
import contextlib, fcntl, os, re, subprocess, time, zipfile
from pathlib import Path


def _git(git_dir: str, vault: str, *args: str) -> str:
    cmd = ["git", "--git-dir", git_dir, "--work-tree", vault, "-c", "user.name=gardener",
           "-c", "user.email=gardener@localhost", "-c", "core.quotepath=off",
           "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.eol=lf", *args]  # byte-exact snapshots
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


@contextlib.contextmanager
def vault_lock(git_dir: str, waiting=lambda: None):
    """One writer at a time: a batch's "before", its changes and its "after" must not interleave with another batch or an
    undo. `waiting` is called while someone else holds it."""
    path = Path(git_dir + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waiting()
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def head_label(git_dir: str, vault: str) -> str:
    """Label of the newest snapshot, or "" when there is none."""
    return _head(git_dir, vault)[0]


def snapshot(git_dir: str, vault: str, label: str) -> str:
    """Commit the whole vault state (allows empty). Returns the commit sha. A retry that finds its own label already on an
    identical tree returns that commit instead of stacking a duplicate."""
    gd = Path(git_dir)
    if not (gd / "HEAD").exists():
        gd.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", str(gd)], check=True)
        (gd / "info").mkdir(exist_ok=True)

    # info/attributes outranks any .gitattributes inside the vault: never convert line endings or filter content
    (gd / "info").mkdir(exist_ok=True)
    (gd / "info" / "attributes").write_text("* -text -eol -filter -diff\n")
    nested = _nested_repos(vault)
    (gd / "info" / "exclude").write_text(".obsidian/workspace*.json\n.trash/\n*.icloud\n"
                                         + "".join("/" + re.sub(r"([*?\[\]\\])", r"\\\1", d) + "/\n" for d in nested))
    _git(git_dir, vault, "add", "-A")
    _add_ignored_notes(git_dir, vault, nested)
    if _head(git_dir, vault) == (label, _git(git_dir, vault, "write-tree")):
        return _git(git_dir, vault, "rev-parse", "HEAD")
    _git(git_dir, vault, "commit", "-q", "--allow-empty", "-m", label)
    return _git(git_dir, vault, "rev-parse", "HEAD")


def _nested_repos(vault: str) -> list[str]:
    """Folders in the vault that are git repositories of their own. Nothing in them is ever edited (paths_guard), so they are
    left out of snapshots; one without a commit would otherwise make `git add` fail."""
    root, found = Path(vault), []
    for folder, subs, files in os.walk(root):
        if (".git" in subs or ".git" in files) and Path(folder) != root:
            found.append(Path(folder).relative_to(root).as_posix())
            subs.clear()
        subs[:] = [d for d in subs if d not in (".git", ".obsidian", ".trash")]
    return found


def _head(git_dir: str, vault: str) -> tuple[str, str]:
    """(subject, tree) of HEAD, or blanks before the first commit."""
    try:
        subject, _, tree = _git(git_dir, vault, "log", "-1", "--format=%s%x00%T").partition("\0")
    except (subprocess.CalledProcessError, OSError):
        return "", ""
    return subject, tree


def _add_ignored_notes(git_dir: str, vault: str, nested: list[str]) -> None:
    """A .gitignore in the vault must not leave notes out of the snapshot: what gets edited has to be restorable."""
    found = _git(git_dir, vault, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--full-name",
                 "--", ":(top,glob)**/*.md").split("\0")
    notes = [f":(top,literal){p}" for p in found if p and ".trash" not in p.split("/") and not p.startswith(".obsidian/")
             and not p.startswith(tuple(d + "/" for d in nested))]
    for i in range(0, len(notes), 200):
        _git(git_dir, vault, "add", "-f", "--", *notes[i:i + 200])


def zip_fallback(vault: str, out_zip: str) -> str:
    base = Path(vault)
    Path(out_zip).parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for p in base.rglob("*"):
            if p.is_file() and ".trash" not in p.parts:
                z.write(p, p.relative_to(base).as_posix())
    return out_zip


def snapshot_or_zip(git_dir: str, vault: str, label: str) -> str:
    """Normal git snapshot; if git is missing or fails, a zip of the vault next to the snapshot repo instead (never apply unprotected).
    Returns the commit sha, or "zip:<path>"."""
    try:
        return snapshot(git_dir, vault, label)
    except (subprocess.CalledProcessError, OSError):
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return "zip:" + zip_fallback(vault, str(Path(git_dir).parent / "snapshot-zips" / f"{stamp}-{safe}.zip"))
