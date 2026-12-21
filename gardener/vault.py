"""Read-only vault scanning. Pure functions, no Temporal imports."""
from __future__ import annotations
import re
from pathlib import Path
import yaml
from .paths_guard import safe_path
from .models import Note

_WIKI = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
_TAG = re.compile(r"(?<![\w/])#([A-Za-z][\w/-]*)")
_FM = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def parse_note(rel: str, text: str) -> Note:
    fm: dict = {}
    body = text
    m = _FM.match(text)
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
            fm = loaded if isinstance(loaded, dict) else {}
        except yaml.YAMLError:
            fm = {}
        body = text[m.end():]
    stem = Path(rel).stem
    links = sorted({Path(t.strip()).name.lower() for t in _WIKI.findall(body)})
    tags = sorted(set(_TAG.findall(body)) | {str(t) for t in (fm.get("tags") or []) if isinstance(fm.get("tags"), list)})
    return Note(path=rel, title=stem, links=links, tags=tags, frontmatter=fm, size=len(text), body=body)


def scan_vault(root: str, ignore_dirs: list[str]) -> list[Note]:
    base = Path(root)
    ignore = set(ignore_dirs)
    notes: list[Note] = []
    for p in sorted(base.rglob("*.md")):
        rel = p.relative_to(base)
        if safe_path(root, rel.as_posix()) is None:
            continue   # a symlink can show an outside or ignored note under another path: never read through one
        if any(part in ignore for part in rel.parts[:-1]):
            continue
        note = parse_note(rel.as_posix(), p.read_text(encoding="utf-8-sig", errors="replace"))  # utf-8-sig: a BOM must not hide the frontmatter
        note.mtime = p.stat().st_mtime
        notes.append(note)
    return notes
