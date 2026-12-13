# Contributing

    python -m venv .venv && .venv/bin/pip install -e '.[dev]'
    .venv/bin/pytest -q

Tests use Temporal's local test server (downloaded on first run). Keep changes small and tested; the design rule is simplicity: only what
passes the rule in `decisions.py` is written, and nothing touching `no_llm_folders` is changed or sent to an API (there are tests for both).
A workflow change needs a `workflow.patched` guard unless it is deployed with nothing running; new `Proposal` fields need defaults.

## Workflow
Changes go through a branch and a pull request; `main` only receives squash-merges with passing CI (ubuntu with Python 3.11 to 3.13, macOS with 3.13).
CI runs on pull requests, and every push to one costs minutes, so run `pytest` and `ruff` locally first and push when it passes.
Fill in the pull request template: what changed, how you verified it, and whether it touches privacy, workflow code or vault writes.
Never put note contents, API keys or private folder names in an issue, a pull request, a test fixture or a log line. Test fixtures use made-up notes.

## Golden tests
`tests/test_golden.py` runs the planners on the demo's sample vault and compares every proposal (action, confidence, reason, evidence numbers) with
`tests/goldens/sample_vault.json`. If you change planner behaviour on purpose, run `pytest tests/test_golden.py --update-goldens`, then review and commit the
diff: it shows reviewers exactly what the change does to real proposals. An unexpected diff means the change did more than you meant.
