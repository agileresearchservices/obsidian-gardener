"""Guards for a release, and the release notes. Used by .github/workflows/release.yml; run it yourself before tagging:

    python scripts/release_check.py v0.1.0

Fails unless the tag equals the version in pyproject.toml, the version is still 0.x (1.0 is a deliberate decision: change this file),
and CHANGELOG.md has a section for it. Prints that section."""
from __future__ import annotations
import re, sys, tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def project_version(pyproject: str) -> str:
    return tomllib.loads(pyproject)["project"]["version"]


def release_notes(tag: str, pyproject: str, changelog: str) -> str:
    version = project_version(pyproject)
    if tag != f"v{version}":
        raise ValueError(f"tag {tag!r} does not match the pyproject.toml version {version!r} (expected v{version})")
    if not re.fullmatch(r"0\.\d+\.\d+", version):
        raise ValueError(f"version {version!r} is not 0.x.y: releasing 1.0 or later needs a decision (and an edit to this check)")
    m = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|^\[[^\]]+\]:|\Z)", changelog, re.M | re.S)
    if not m or not m.group(1).strip():
        raise ValueError(f"CHANGELOG.md has no '## [{version}]' section with entries")
    return m.group(1).strip() + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        print(release_notes(argv[0], (ROOT / "pyproject.toml").read_text(), (ROOT / "CHANGELOG.md").read_text()), end="")
    except ValueError as e:
        print(f"release check failed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
