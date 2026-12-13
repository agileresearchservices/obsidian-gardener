"""The only code that writes to the vault. Idempotent so Temporal retries are safe."""
from __future__ import annotations
import logging, re
from pathlib import Path
from .models import Proposal, DriftConfig
from .privacy import is_private
from .paths_guard import safe_path
from .propagate import change_hash, find_section_end
from .rawio import SkipFile, load, save
from .vault import parse_note

log = logging.getLogger(__name__)
_LINK = re.compile(r"(\[\[)([^\]|#]+)((?:#[^\]|]*)?(?:\|[^\]]*)?\]\])")


def rewrite_links(text: str, old_rel: str, new_rel: str) -> str:
    """Rewrite only path-qualified links to the moved note; stem-only links keep resolving."""
    old_p, new_p = old_rel.removesuffix(".md"), new_rel.removesuffix(".md")

    def sub(m: re.Match) -> str:
        target = m.group(2).strip().removesuffix(".md")
        return f"{m.group(1)}{new_p}{m.group(3)}" if target == old_p else m.group(0)

    return _LINK.sub(sub, text)


def apply_move(vault: str, p: Proposal, ignore: tuple[str, ...] = (".obsidian", ".git", ".trash"), private: tuple[str, ...] = ()) -> str:
    """Returns applied | already_applied | skipped:<reason>, with "+skipped:links_not_rewritten:<n>" appended when some notes
    that link to the old path could not be updated."""
    root = Path(vault)
    src, dst = safe_path(vault, p.target), safe_path(vault, p.payload["to"])
    if src is None or dst is None:
        return "skipped:outside_vault"
    if not src.exists():
        if not dst.exists():
            return "skipped:source_missing"
        # a retry after the worker died between the rename and the link rewrite: finish the rewrite
        return _with_failures("already_applied", relink(root, p.target, p.payload["to"], public(root, _notes(root, ignore), private)))
    if dst.exists():
        return "skipped:destination_exists"
    mds = _notes(root, ignore)  # one walk serves the clash check and the link rewrite
    # moving would make [[stem]] ambiguous if another note already has this stem
    if any(m.name == src.name and m != src for m in mds):
        return "skipped:stem_collision"
    open_notes = public(root, mds, private)
    if any(_would_rewrite(m, p.target, p.payload["to"]) for m in set(mds) - set(open_notes)):
        return "skipped:linked_from_private"   # moving would mean editing a private note, or breaking its link
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    return _with_failures("applied", relink(root, p.target, p.payload["to"], [dst if m == src else m for m in open_notes]))


def public(root: Path, notes: list[Path], private: tuple[str, ...]) -> list[Path]:
    cfg = DriftConfig(no_llm_folders=list(private))
    return [m for m in notes if not is_private(m.relative_to(root).as_posix(), cfg)]


def _would_rewrite(md: Path, old_rel: str, new_rel: str) -> bool:
    try:
        text = load(md).text
    except (SkipFile, OSError):
        return False   # relink could not write it either
    return rewrite_links(text, old_rel, new_rel) != text


def _notes(root: Path, ignore: tuple[str, ...]) -> list[Path]:
    return [m for m in root.rglob("*.md")
            if not set(ignore) & set(m.relative_to(root).parts) and safe_path(str(root), m.relative_to(root).as_posix()) is not None]


def relink(root: Path, old_rel: str, new_rel: str, notes: list[Path]) -> int:
    """Point path-qualified links at the note's new place. One note that can't be written never stops the others;
    returns how many notes still link to the old path."""
    failed = 0
    old = old_rel.removesuffix(".md").encode()
    for md in notes:
        if md.is_symlink():
            continue
        try:
            tf = load(md)
            n = rewrite_links(tf.text, old_rel, new_rel)
            if n != tf.text:
                save(md, tf, n)
        except (SkipFile, OSError) as e:
            why = e.reason if isinstance(e, SkipFile) else type(e).__name__
            log.warning("not rewriting links in %s (%s)", md.relative_to(root), why)
            try:
                failed += old in md.read_bytes()
            except OSError:
                failed += 1
    return failed


def _with_failures(status: str, failed: int) -> str:
    return f"{status}+skipped:links_not_rewritten:{failed}" if failed else status


def _stem(target: str) -> str:
    return target.strip().rstrip("\\").removesuffix(".md").rsplit("/", 1)[-1].casefold()


def apply_add_link(vault: str, p: Proposal) -> str:
    """Add [[link]] to the note's '## Related' section (created at the end if missing). Idempotent: any existing wikilink to
    that note counts, whatever its alias, heading or folder."""
    path = safe_path(vault, p.target)
    if path is None:
        return "skipped:outside_vault"
    if not path.exists():
        return "skipped:source_missing"
    link = f"[[{p.payload['link']}]]"
    try:
        tf = load(path)
    except SkipFile as e:
        return f"skipped:{e.reason}"
    text = tf.text
    if any(_stem(m.group(2)) == _stem(p.payload["link"]) for m in _LINK.finditer(text)):
        return "already_applied"
    want = p.payload.get("target_hash")   # absent on proposals planned before this check existed
    if want and change_hash(parse_note(p.target, text)) != want:
        return "skipped:changed_since_plan"
    at = find_section_end(text, "Related")
    if at is None:
        text = text.rstrip("\n") + f"\n\n## Related\n- {link}\n"
    else:
        text = text[:at].rstrip("\n") + f"\n- {link}\n" + text[at:]
    save(path, tf, text)
    return "applied"
