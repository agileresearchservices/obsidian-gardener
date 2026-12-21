"""Changes a person directs from the chat and approves, one at a time: create a note, replace a note's text, delete a note.

This is the one way a write happens that no rule decided (`decisions.skip_reason`): a model proposes, the person sees the exact diff and
approves it, and only then does anything change. The approval is a sha256 over what was shown (operation, path, the bytes the model read, the
bytes it wants written). It is checked again here, under the vault lock, against the file as it is now: a note edited since the proposal, or
a proposal changed after it was shown, is refused, never merged.

  stage_change(...)        read-only: checks the path, writes the new text outside the vault, returns the change and its diff
  apply_user_change(...)   the write: atomic, byte-exact (a CRLF or BOM note keeps them), never over a file it did not read
  A delete moves the note to `.trash/` (Obsidian's own trash, not searched, not snapshotted); `gardener undo` restores it from the snapshot.

Nothing here decides *whether* to write and nothing here runs by itself: the caller holds the approval and `snapshot.vault_lock`."""
from __future__ import annotations
import difflib, hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from .applier import _move_new, _notes
from .paths_guard import safe_path
from .rawio import SkipFile, TextFile, decode, encode, write_atomic, write_new

OPS = ("create", "replace", "delete")
MAX_CHARS = 200_000    # of one note's new text
MAX_DIFF = 20_000      # characters of diff returned for display
SKIP_DIRS = (".obsidian", ".git", ".trash")


class RefusedChange(ValueError):
    """The change cannot be proposed (bad path, no such note, a file that cannot be round-tripped, too long)."""


@dataclass
class UserChange:
    op: str                 # create | replace | delete
    path: str               # vault-relative, posix, ends in .md
    staged: str = ""        # file holding the new text (create, replace): <home>/imports/chat/<new_hash>
    new_hash: str = ""      # sha256 of the bytes to write ("" for delete)
    base_hash: str = ""     # sha256 of the file the model read ("" for create)
    approval: str = ""      # what the person approved: digest(op, path, base_hash, new_hash); empty until they do


def digest(op: str, path: str, base_hash: str, new_hash: str) -> str:
    return hashlib.sha256("\x00".join((op, path, base_hash, new_hash)).encode()).hexdigest()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_path(vault: str, path: str) -> Path:
    """The file a change may touch: a markdown note inside the vault, not in a system or hidden folder, not behind a symlink."""
    p = PurePosixPath(path)
    if p.is_absolute() or ".." in p.parts or not path.endswith(".md") or any(part.startswith(".") for part in p.parts):
        raise RefusedChange(f"'{path}' is not a note path inside the vault (a relative .md path outside hidden folders)")
    dest = safe_path(vault, path)
    if dest is None:
        raise RefusedChange(f"'{path}' is outside the vault or behind a symlink")
    return dest


def _show(old: str, new: str, path: str) -> str:
    diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}", n=3))
    return diff if len(diff) <= MAX_DIFF else diff[:MAX_DIFF] + "\n… (diff cut; the whole change is still what is written)\n"


def stage_change(home: str | Path, vault: str, op: str, path: str, text: str | None = None) -> tuple[UserChange, str]:
    """Check a proposed change and prepare it. Writes only the new text, content-addressed, under <home>/imports/chat/. Returns the change
    (approval empty) and the diff to show. Raises RefusedChange."""
    if op not in OPS:
        raise RefusedChange(f"operation must be one of {', '.join(OPS)}")
    dest = check_path(vault, path)
    cur = dest.read_bytes() if dest.is_file() else None
    tf: TextFile | None = None
    if cur is not None:
        try:
            tf = decode(cur)
        except SkipFile as e:
            raise RefusedChange(f"'{path}' cannot be edited without changing it elsewhere ({e.reason})") from None
    if op == "create":
        if cur is not None or dest.exists():
            raise RefusedChange(f"'{path}' already exists: replace it instead")
    elif cur is None:
        raise RefusedChange(f"There is no note at '{path}'")
    if op == "delete":
        return UserChange("delete", path, base_hash=_sha(cur)), _show(tf.text, "", path)
    if text is None or not text.strip():
        raise RefusedChange("the new text is empty: delete the note instead")
    if len(text) > MAX_CHARS:
        raise RefusedChange(f"the new text is longer than {MAX_CHARS} characters")
    if "\x00" in text:
        raise RefusedChange("the new text holds a null character")
    new_text = text.replace("\r\n", "\n")
    data = encode(tf or TextFile(new_text, "\n", False), new_text.rstrip("\n") + "\n" if op == "create" else new_text)
    staged = Path(home).expanduser() / "imports" / "chat" / _sha(data)
    staged.parent.mkdir(parents=True, exist_ok=True)
    if not staged.exists():
        write_new(staged, data)
    return (UserChange(op, path, str(staged), _sha(data), _sha(cur) if cur is not None else ""),
            _show(tf.text if tf else "", decode(data).text, path))


def approve(change: UserChange) -> UserChange:
    """The change with the approval of what it says: call this only when the person has seen the diff of this very change."""
    return UserChange(change.op, change.path, change.staged, change.new_hash, change.base_hash,
                      digest(change.op, change.path, change.base_hash, change.new_hash))


def apply_user_change(vault: str, ch: UserChange) -> str:
    """applied | already_applied | skipped:<reason>. Idempotent, so a retried activity is safe. The caller holds `snapshot.vault_lock`."""
    try:
        dest = check_path(vault, ch.path)
    except RefusedChange:
        return "skipped:outside_vault"
    if ch.op not in OPS:
        return "skipped:unsupported_action"
    cur = dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
    data = b""
    if ch.op != "delete":
        staged = Path(ch.staged)
        if staged.parent.name != "chat" or staged.parent.parent.name != "imports":
            return "skipped:not_staged"
        try:
            data = staged.read_bytes()
        except FileNotFoundError:
            return "already_applied" if cur is not None and _sha(cur) == ch.new_hash else "skipped:staged_missing"
        if _sha(data) != ch.new_hash:
            return "skipped:staged_changed"
        if cur is not None and cur == data:
            return "already_applied"
    if ch.op == "delete" and cur is None:
        trashed = _trash_copy(vault, ch)
        return "already_applied" if trashed else "skipped:source_missing"
    if not ch.approval or ch.approval != digest(ch.op, ch.path, ch.base_hash, ch.new_hash):
        return "skipped:not_approved"
    if ch.op == "create":
        if cur is not None or dest.exists():
            return "skipped:destination_exists"
        if any(m.name == dest.name for m in _notes(Path(vault), SKIP_DIRS)):
            return "skipped:stem_collision"   # [[stem]] must stay unambiguous
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            write_new(dest, data)
        except FileExistsError:
            return "skipped:destination_exists"
        return "applied"
    if cur is None:
        return "skipped:source_missing"
    if _sha(cur) != ch.base_hash:
        return "skipped:changed_since_proposal"   # edited since the model read it: never merged, the model proposes again
    if ch.op == "replace":
        write_atomic(dest, data)
        return "applied"
    return _trash(vault, dest, ch.path)


def _trash_copy(vault: str, ch: UserChange) -> bool:
    base = Path(vault) / ".trash" / ch.path
    return any(f.is_file() and _sha(f.read_bytes()) == ch.base_hash for f in [base, *sorted(base.parent.glob(base.name + ".*"))]) if base.parent.is_dir() else False


def _trash(vault: str, src: Path, rel: str) -> str:
    """Move the note into the vault's `.trash/`, never over something already there."""
    target = Path(vault) / ".trash" / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    for n in range(100):
        dst = target if n == 0 else target.with_name(f"{target.name}.{n}")
        if _move_new(src, dst):
            return "applied"
    return "skipped:trash_full"


def check_batch(changes: list[UserChange]) -> dict[str, str]:
    """Problems that make a whole set of changes unsafe to apply together: {path: why}. A delete and a create with the same file name in one
    batch would read as a move to `gardener undo`; one path twice is ambiguous."""
    out: dict[str, str] = {}
    seen: set[str] = set()
    for ch in changes:
        if ch.path in seen:
            out[ch.path] = "skipped:duplicate_path"
        seen.add(ch.path)
    gone = {PurePosixPath(c.path).name for c in changes if c.op == "delete"}
    for ch in changes:
        if ch.op == "create" and PurePosixPath(ch.path).name in gone:
            out[ch.path] = "skipped:delete_and_create_same_name"
    return out
