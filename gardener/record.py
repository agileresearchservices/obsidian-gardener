"""What Gardener itself added to this computer, so that uninstall only ever offers to remove that.

One `kind name` line each in ~/.config/gardener/installed, for example `brew temporal` or `model nomic-embed-text`.
Kept outside ~/.gardener, so it survives an uninstall that keeps those things. install.sh writes the same file."""
from __future__ import annotations
from pathlib import Path

from .rawio import write_atomic


def path() -> Path:
    return Path.home() / ".config" / "gardener" / "installed"


def read() -> list[tuple[str, str]]:
    try:
        lines = path().read_text().splitlines()
    except FileNotFoundError:
        return []
    return [(kind, name) for kind, _, name in (line.strip().partition(" ") for line in lines) if name]


def _write(entries: list[tuple[str, str]]) -> None:
    if not entries:
        path().unlink(missing_ok=True)
        return
    path().parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path(), "".join(f"{kind} {name}\n" for kind, name in entries).encode())


def add(kind: str, name: str) -> None:
    if (kind, name) not in read():
        _write([*read(), (kind, name)])


def remove(kind: str, name: str) -> None:
    _write([e for e in read() if e != (kind, name)])
