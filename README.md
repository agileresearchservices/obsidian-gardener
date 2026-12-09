# Obsidian Gardener (step 3: read-only drift detector)

Plain Temporal (Python). `DriftDetectorWorkflow` scans a vault, writes `drift-<stamp>.md` to a report dir **outside** the vault.

    python -m venv .venv && .venv/bin/pip install -e . pytest pytest-asyncio
    .venv/bin/pytest -q
    temporal server start-dev
    .venv/bin/python -m gardener.worker
    .venv/bin/python -m gardener.schedule <vault_path> <report_dir>   # weekly

Next: `Proposal` approval signal (models.py already defines Proposal), then batch apply.
