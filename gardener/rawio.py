"""Newline-preserving file I/O. Path.read_text()/write_text() translate CRLF to LF, which would silently rewrite
every line ending in a note the applier touches (noise in diffs, and a source of iCloud conflict copies)."""
from pathlib import Path


def read_raw(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as f:
        return f.read()


def write_raw(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write(text)
