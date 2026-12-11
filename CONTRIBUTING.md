# Contributing

    python -m venv .venv && .venv/bin/pip install -e '.[dev]'
    .venv/bin/pytest -q

Tests use Temporal's local test server (downloaded on first run). Keep changes small and tested; the design rule is simplicity: nothing writes to a
vault without an approved proposal, and anything touching `no_llm_folders` must stay out of Slack and API calls (there are tests for both).
A workflow change needs a `workflow.patched` guard if approvals can be open across a deploy; new `Proposal` fields need defaults.
