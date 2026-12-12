"""One containment check for everything that writes: a proposal's path must stay inside the vault and must not go through a symlink
(a symlink can point into a private folder, or out of the vault)."""
from __future__ import annotations
from pathlib import Path, PurePosixPath


def safe_path(vault: str, rel: str) -> Path | None:
    parts = PurePosixPath(rel).parts
    if not parts or PurePosixPath(rel).is_absolute() or ".." in parts:
        return None
    path = Path(vault)
    for part in parts:
        path = path / part
        if path.is_symlink():
            return None
    return path
