#!/bin/sh
# The project's "test" check, run on your machine instead of in GitHub Actions: no minutes used. Not required to merge.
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
plugin_tests() {
    # ui has no dependencies of its own, so it is always installed and tested
    "$python" -m pip install -q --no-deps -e plugins/ui && "$python" -m pytest -q plugins/ui/tests || return 1
    # wispr only where it is installed: the core checks never need its dependencies
    if "$python" -c "import gardener_wispr" 2>/dev/null; then
        "$python" -m pytest -q plugins/wispr/tests
    else
        echo "note: the wispr plugin is not installed, so its tests were skipped (pip install --no-deps -e plugins/wispr mcp==2.3.0)" >&2
    fi
    # speech is standard library only (Kokoro runs in its own environment), so it is tested whenever the core is
    "$python" -m pip install -q --no-deps -e plugins/speech && "$python" -m pytest -q plugins/speech/tests || return 1
    # mcp likewise needs the mcp library
    if "$python" -c "import gardener_mcp" 2>/dev/null; then
        "$python" -m pytest -q plugins/mcp/tests
    else
        echo "note: the mcp plugin is not installed, so its tests were skipped (pip install --no-deps -e plugins/mcp mcp==2.3.0)" >&2
    fi
}

builds() {   # a fresh install must work, and hold only what is in the source: tests run on an editable install, which shows neither
    out=$(mktemp -d) && git archive HEAD | tar -x -C "$out" || return 1
    ok=0
    for spec in .:gardener plugins/ui:gardener_ui plugins/wispr:gardener_wispr plugins/mcp:gardener_mcp plugins/speech:gardener_speech; do
        dir=$out/${spec%:*} pkg=${spec#*:}
        mkdir -p "$dir/build/lib/$pkg" && touch "$dir/build/lib/$pkg/leftover.py" \
            && "$python" -m pip wheel -q --no-deps -w "$dir/dist" "$dir" >/dev/null 2>&1 \
            && ! "$python" -m zipfile -l "$dir"/dist/*.whl | grep -q leftover || ok=1   # a deleted file must not come back from build/
    done
    rm -rf "$out"; return $ok
}

if builds && "$python" -m ruff check gardener tests scripts plugins && GARDENER_PACKAGING=1 "$python" -m pytest -q && plugin_tests; then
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
