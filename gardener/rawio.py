"""The only way the applier reads or writes note files. Goals: a note we touch changes ONLY where we meant to change it.

Why not Path.read_text()/write_text(): they translate CRLF to LF on read (universal newlines) and write LF back, so a
single edit would silently rewrite every line ending in the file; they also choke on a UTF-8 BOM or non-UTF-8 bytes.

Instead a note is loaded as bytes into a TextFile: BOM remembered, a *consistent* line ending (all LF or all CRLF)
remembered, and the text exposed with LF only so the editing code has one case to handle. save() puts the BOM and the
original line ending back and replaces the file atomically. Anything we cannot round-trip exactly (invalid UTF-8,
mixed or lone-CR line endings) raises SkipFile and is left untouched."""
from __future__ import annotations
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

_BOM = b"\xef\xbb\xbf"


class SkipFile(Exception):
    """This file can't be edited without risking unintended changes; callers report `skipped:<reason>`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class TextFile:
    text: str  # LF-only
    eol: str  # "\n" or "\r\n": what to write back
    bom: bool


def decode(data: bytes) -> TextFile:
    bom = data.startswith(_BOM)
    if bom:
        data = data[len(_BOM):]
    crlf = data.count(b"\r\n")
    lone_cr = data.count(b"\r") - crlf
    lf = data.count(b"\n") - crlf
    if lone_cr:
        raise SkipFile("unsupported_line_endings")
    if crlf and lf:
        raise SkipFile("mixed_line_endings")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SkipFile("not_utf8") from None
    return TextFile(text.replace("\r\n", "\n"), "\r\n" if crlf else "\n", bom)


def encode(tf: TextFile, text: str) -> bytes:
    out = text.replace("\n", tf.eol).encode("utf-8")
    return (_BOM + out) if tf.bom else out


def load(path: Path) -> TextFile:
    if path.is_symlink():
        raise SkipFile("symlink")   # saving would replace the link with a copy of its target
    return decode(path.read_bytes())


def _fresh(tmp: Path):
    """Open a temp file that is new: whatever has that name (a leftover, or a symlink pointing elsewhere) is removed, not written
    through."""
    tmp.unlink(missing_ok=True)
    return os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), "wb")


def write_atomic(path: Path, data: bytes) -> None:
    """Write a sibling temp file, fsync, keep the old file's permissions, os.replace. A crash leaves the old file or the new
    one, never a truncated one."""
    tmp = path.with_name(f".{path.name}.gardener-tmp")
    try:
        with _fresh(tmp) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_new(path: Path, data: bytes) -> None:
    """Like write_atomic for a file that must not exist: raises FileExistsError rather than replace one."""
    tmp = path.with_name(f".{path.name}.gardener-tmp")
    try:
        with _fresh(tmp) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path: Path, tf: TextFile, new_text: str) -> None:
    write_atomic(path, encode(tf, new_text))
