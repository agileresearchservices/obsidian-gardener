"""Long-term memory for the chat agent is notes in the vault, under `Memory/`: the person can read, edit and delete them in Obsidian, and
search finds them like any note. Nothing here writes: `build_memory_note` makes the path and text of one memory, which goes through the
same approval and write path as every other change a person asks for.

The folder is in `DriftConfig.ignore_dirs`, so the jobs (reorg, links, frontmatter, propagate) never move, tag or add to a memory; it is
not in `index_ignore_dirs`, so memories are searched. A memory is persistent, searched and trusted, so one the agent proposed after
reading outside text (a note, a message, an email) is marked `provenance: untrusted` and says so at the top of the note."""
from __future__ import annotations
import datetime, re
import yaml
from .models import Note
from .propagate import safe_addendum

MEMORY_DIR = "Memory"
KINDS = ("preference", "fact", "decision", "person", "project")
PROVENANCE = ("user", "untrusted")   # said by the person in the chat / proposed after the agent read text the person did not write
MAX_TITLE = 60


class MemoryError(ValueError):
    pass


def is_memory_path(path: str) -> bool:
    return path.split("/", 1)[0] == MEMORY_DIR and "/" in path


def _slug(title: str) -> str:
    s = re.sub(r"[^\w\- ]+", " ", title, flags=re.UNICODE).strip()
    s = re.sub(r"\s+", " ", s)[:MAX_TITLE].strip(" -.")
    if not s:
        raise MemoryError("a memory needs a title")
    return s


def build_memory_note(kind: str, title: str, text: str, source: str = "", provenance: str = "user",
                      today: datetime.date | None = None) -> tuple[str, str]:
    """(vault-relative path, file text) of one memory. The text is made inert (no links, tags, embeds or code) and short: one fact per note."""
    if kind not in KINDS:
        raise MemoryError(f"kind must be one of {', '.join(KINDS)}")
    if provenance not in PROVENANCE:
        raise MemoryError(f"provenance must be one of {', '.join(PROVENANCE)}")
    body = safe_addendum(text)
    if not body:
        raise MemoryError("a memory needs some text")
    day = (today or datetime.date.today()).isoformat()
    fm = {"type": "memory", "kind": kind, "provenance": provenance, "updated": day}
    if source:
        fm["source"] = safe_addendum(source)[:200]
    head = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).rstrip()
    warn = "> [!warning] Proposed after reading text you did not write. Check it before you rely on it.\n\n" if provenance == "untrusted" else ""
    return f"{MEMORY_DIR}/{_slug(title)}.md", f"---\n{head}\n---\n{warn}{body}\n"


def memory_info(note: Note) -> dict | None:
    """kind, provenance and updated of a memory note, or None when the note is not one."""
    fm = note.frontmatter
    if not is_memory_path(note.path) or fm.get("type") != "memory":
        return None
    return {"kind": str(fm.get("kind", "")), "provenance": str(fm.get("provenance", "")), "updated": str(fm.get("updated", ""))}
