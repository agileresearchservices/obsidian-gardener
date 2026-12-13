#!/bin/sh
# The required "test" check, run on your machine instead of in GitHub Actions: no minutes used.
# Commit and push, then run this from the repository root. It tests the committed code and marks that commit on GitHub.
set -eu
cd "$(dirname "$0")/.."

[ -z "$(git status --porcelain)" ] || { echo "commit your changes first: the check covers a commit, not the working folder" >&2; exit 1; }
sha=$(git rev-parse HEAD)
repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
gh api "repos/$repo/commits/$sha" --silent 2>/dev/null || { echo "push $sha first" >&2; exit 1; }

python=${PYTHON:-python3}
[ -z "${PYTHON:-}" ] && [ -x .venv/bin/python ] && python=.venv/bin/python

report() { gh api "repos/$repo/statuses/$sha" --silent -f state="$1" -f context=test -f description="$2"; }

scan="ruff and pytest"
report pending "running on a local machine"
plugin_tests() {   # only where the plugin is installed: the core checks never need its dependencies
    if "$python" -c "import gardener_wispr" 2>/dev/null; then
        "$python" -m pytest -q plugins/wispr/tests
    else
        echo "note: the wispr plugin is not installed, so its tests were skipped (pip install --no-deps -e plugins/wispr mcp==2.3.0)" >&2
    fi
}

builds() {   # a fresh install must work, and hold only what is in the source: tests run on an editable install, which shows neither
    out=$(mktemp -d) && git archive HEAD | tar -x -C "$out" && mkdir -p "$out/build/lib/gardener" && touch "$out/build/lib/gardener/leftover.py" \
        && "$python" -m pip wheel -q --no-deps -w "$out/dist" "$out" >/dev/null 2>&1 \
        && ! "$python" -m zipfile -l "$out"/dist/*.whl | grep -q leftover   # a deleted file must not come back from build/
    ok=$?; rm -rf "$out"; return $ok
}

if builds && "$python" -m ruff check gardener tests scripts plugins && "$python" -m pytest -q && plugin_tests; then
    if command -v gitleaks >/dev/null; then
        gitleaks git --redact --log-opts="origin/main..HEAD" . || { report failure "secret scan failed (local)"; exit 1; }
        scan="ruff, pytest and secret scan"
    else
        echo "note: gitleaks is not installed, so no secret scan (brew install gitleaks)" >&2
    fi
    report success "$scan passed (local)"
    echo "marked $sha as passed: $scan"
else
    report failure "the package build, ruff or pytest failed (local)"
    exit 1
fi
