# Obsidian Gardener (step 3: read-only drift detector)

Plain Temporal (Python). `DriftDetectorWorkflow` scans a vault, writes `drift-<stamp>.md` to a report dir **outside** the vault.

    python -m venv .venv && .venv/bin/pip install -e . pytest pytest-asyncio
    .venv/bin/pytest -q
    temporal server start-dev
    .venv/bin/python -m gardener.worker
    .venv/bin/python -m gardener.schedule <vault_path> <report_dir>   # weekly

Modes: ReorgInput(mode="reorg"|"links"). Approve with `python -m gardener.approve yes <wf> "link:*"`. Set `opensearch_url` (e.g. http://localhost:9201) to use the hybrid-obsidian-mcp index (`obsidian_notes` + `_docs`; its `file_path` values must match this vault). Otherwise a local TF-IDF stand-in is used.

## SQLite search backend (no OpenSearch needed)
`pip install -e '.[sqlite]'`, then start `ReorgPlanWorkflow` with `mode="links"`, `search_backend="sqlite"`,
`sqlite_path=<file outside the vault>`. Optional semantic signal: `ollama_url="http://localhost:11434"` and
`ollama pull nomic-embed-text`. Without Ollama the index is FTS5-only.

## Claude link judging (Phase 2)
Set `llm_model="claude-opus-5-5"` on a `mode="links"` `ReorgInput`. Run a worker that holds credentials:
`GARDENER_ROLE=llm python -m gardener.worker` (control also serves the LLM queue). Credentials: `ANTHROPIC_API_KEY`
or `ant auth login`. Per note, only titles, tags and the first 700 chars of each note are sent; any failure keeps the
heuristic proposal tagged "(unjudged)". Empty `llm_model` keeps everything local.
