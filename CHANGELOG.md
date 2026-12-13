# Changelog

All notable changes are recorded here, in the format of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
[the pre-1.0 policy](docs/operations.md#versions).

## [Unreleased]
**If you are upgrading, read [Upgrading](docs/operations.md#upgrading): private folders are gone.**

### Changed
- Ollama and `nomic-embed-text` are now required: `gardener doctor` fails and `gardener run` stops without them.
- Claude is used only after you say yes in `gardener setup`; a credential on its own is not enough. An existing install with Claude jobs
  on is asked once.
- Gardener runs its own Temporal server on ports 7234 (UI 8234), on 127.0.0.1 only. It no longer uses one on 7233; set-up moves an
  existing install over.
- The web page is now the optional `ui` plugin. `gardener setup` repairs the old `ui` service.
- Plugins are installed from the same commit as Gardener.
- Imported notes show bold and italics typed in Wispr, and dollar amounts are no longer read as formulas.
- Imported meeting summaries no longer show stray backslashes around bold text.
- An imported meeting with no transcript says so, instead of silently having no Transcript section.
- `add_link`'s default floor is 0.55 (was 0.8, above what real search scores reach, so no link was ever added). Claude must still keep a link.
- A build no longer carries files left in `build/` by an earlier one.
- `gardener run links` asks Claude without `--llm`; before, a hand run could never add a link.
- `gardener wispr login` imports your whole meeting history at once; `gardener import` defaults to everything.

### Removed
- **Private folders** (`no_llm_folders`, `--private`, `--no-llm-folder`). With Claude on, any note can be sent to the Anthropic API. A
  config that still lists private folders does not turn Claude on by itself.
- `gardener wispr list` and `status`, `login --sign-in-only`, the `search_attributes` option, the `reorg_`, `tag_` threshold and
  `link_` settings (built-in values apply; `doctor` names any still in `config.json`), and support for runs started by earlier builds.
### Added
- `gardener setup`: guided set-up that asks for your vault, signs you in, adds or removes plugins and starts the jobs. Safe to run again.
  `install.sh` starts it.
- `gardener uninstall`: guided removal that keeps a backup by default and never removes what Gardener did not install.
- Optional plugins, and a Wispr Flow plugin that imports your meetings, files and tags them ([docs/plugins.md](docs/plugins.md)):
  `gardener wispr login`, `gardener import wispr`, and a `create_note` action that never overwrites and is reversible.

## [0.1.0] - not yet released
The first release.

### Added
- One `gardener` command: `init`, `doctor`, `status`, `up`, `run`, `history`, `undo`, `schedule`, `service`, `demo`.
- Jobs for missing frontmatter, tags learned from your own vault, duplicate-tag merges, loose-note triage into your folders, related-note links, and
  propagation of changed decisions into affected notes.
- `install.sh` installs Gardener and whatever it is missing on macOS or Linux; it is safe to run again and has `--dry-run`.
- Every dependency is pinned to an exact version.
- `gardener schedule install` creates the schedules enabled (`links` and `propagate` only if Claude works); `--paused` turns that off.
- `gardener demo` is now an end-to-end test: all five jobs, with Claude, and a pass/fail list (`--offline` leaves Claude out).
- `gardener ui`: a local, read-only web page to browse and search the vault (hybrid, with facets and pages) and watch running jobs, schedules,
  the worker log and recent results; also a `ui` service.
- The worker log gets one line per run: the job and how many notes were checked, applied and skipped.
- The Anthropic API key can be kept in `~/.gardener/anthropic_api_key`, which background services can read.
- No approvals: each run applies what passes a fixed rule (per-action confidence floors and safety conditions) and logs the rest. `--preview` and
  `"automation": "off"` write nothing.
- Each change is made once: what was applied or undone is not applied again until `gardener history release`, so reverting by hand sticks.
- Left alone rather than changed unchecked: tag lists that would lose characters or comments, nested git repositories, and moves that would
  edit a private note.
- A git snapshot outside the vault around every applied batch (including notes a vault `.gitignore` hides), with `gardener undo`. What you undo is
  never proposed again. Runs that finish together apply one batch at a time.
- Local search (SQLite FTS5 and vectors) over the vault; optional Claude judging of link and propagation proposals.
- Scheduled and event-driven runs, and launchd services on macOS.
- A demo on a throwaway sample vault that touches nothing of yours.

### Security
- Folders listed as private are never sent to the Anthropic API and never changed.
- The data folder is owner-only; `doctor` warns about an Ollama URL on another machine.
- Model-written addenda are applied without review; their text is made inert before it enters a note.
- A private-folder entry is matched forgivingly and checked against the vault; symlinks are not followed; writes cannot leave the vault.
- Writes are atomic and byte-exact, and refuse files that changed since they were proposed.
