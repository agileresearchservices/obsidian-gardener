# Contributing

    python -m venv .venv && .venv/bin/pip install -e '.[dev]'
    .venv/bin/pytest -q

Tests use Temporal's local test server (downloaded on first run). Keep changes small and tested; the design rule is simplicity: nothing writes to a
vault without an approved proposal, and anything touching `no_llm_folders` must stay out of Slack and API calls (there are tests for both).
A workflow change needs a `workflow.patched` guard if approvals can be open across a deploy; new `Proposal` fields need defaults.

## Workflow
Changes go through a branch and a pull request; `main` only receives squash-merges with passing CI (ubuntu and macOS, Python 3.11 and 3.12).
Fill in the pull request template: what changed, how you verified it, and whether it touches privacy, workflow code or vault writes.
Never put note contents, tokens or private folder names in an issue, a pull request, a test fixture or a log line. Test fixtures use made-up notes.

## Golden tests
`tests/test_golden.py` runs the planners on the demo's sample vault and compares every proposal (action, confidence, reason, evidence numbers) with
`tests/goldens/sample_vault.json`. If you change planner behaviour on purpose, run `pytest tests/test_golden.py --update-goldens`, then review and commit the
diff: it shows reviewers exactly what the change does to real proposals. An unexpected diff means the change did more than you meant.
