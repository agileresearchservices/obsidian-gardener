"""Per-folder 'never send to the Anthropic API' rules. Search and indexing stay fully local and unaffected.

A private folder that fails to match protects nothing, so matching is forgiving (Unicode form, letter case, `./`, stray spaces and
slashes, backslashes, absolute or `~` paths) and `init` and `doctor` reject an entry that matches nothing in the vault."""
from __future__ import annotations
import os, unicodedata
from pathlib import Path
from .models import DriftConfig, Note, Proposal


def normalize(path: str) -> str:
    s = unicodedata.normalize("NFC", path.replace("\\", "/")).casefold()
    return "/".join(p for p in (part.strip() for part in s.split("/")) if p not in ("", "."))


def relative_entry(entry: str, vault: str) -> str:
    """A configured folder written as an absolute or `~` path, made relative to the vault. Anything else is returned unchanged."""
    e = entry.strip()
    if not vault or not (e.startswith("~") or os.path.isabs(e)):
        return entry
    try:
        return Path(e).expanduser().resolve().relative_to(Path(vault).expanduser().resolve()).as_posix()
    except ValueError:
        return entry   # outside the vault: matches nothing, and the checks say so


def find_entry(vault: str, entry: str) -> str | None:
    """The vault path (as spelled on disk) that a configured entry names, or None."""
    parts = normalize(relative_entry(entry, vault)).split("/")
    if not parts[0]:
        return None
    here, found = Path(vault).expanduser(), []
    for part in parts:
        try:
            match = next((n for n in sorted(os.listdir(here)) if normalize(n) == part), None)
        except OSError:
            return None
        if match is None:
            return None
        here, found = here / match, [*found, match]
    return "/".join(found)


def unmatched(vault: str, entries: list[str]) -> list[str]:
    return [e for e in entries if find_entry(vault, e) is None]


def is_private(path: str, cfg: DriftConfig) -> bool:
    p = normalize(path)
    return any(p == f or p.startswith(f + "/") for f in map(normalize, cfg.no_llm_folders) if f)


def sendable_links(notes: list[Note], proposals: list[Proposal], cfg: DriftConfig) -> list[Proposal]:
    """Link proposals that may be shown to Claude: neither the source nor the target note is private."""
    if not cfg.no_llm_folders:
        return proposals
    private_titles = {n.title.lower() for n in notes if is_private(n.path, cfg)}
    return [p for p in proposals if not is_private(p.target, cfg) and str(p.payload.get("link", "")).lower() not in private_titles]


def involved_paths(p: Proposal) -> list[str]:
    """Vault paths a proposal touches."""
    paths = [p.target]
    if p.action == "add_addendum" and "<-" in p.id:
        paths.append(p.id.split("<-", 1)[1].rsplit(":", 1)[0])
    if p.action == "add_link" and p.payload.get("link_path"):
        paths.append(p.payload["link_path"])
    if p.action == "move" and p.payload.get("to"):
        paths.append(p.payload["to"])
    return paths


def is_hidden(p: Proposal, cfg: DriftConfig) -> bool:
    """Touches a never-send folder: such a proposal is never applied."""
    return any(is_private(x, cfg) for x in involved_paths(p))
