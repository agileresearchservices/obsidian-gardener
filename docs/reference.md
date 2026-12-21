# Obsidian Gardener: reference

The full reference. New here? Start with the [README](../README.md) and `gardener demo --offline`. `gardener --help` lists the commands.

Plain Temporal (Python) workflows that keep an Obsidian vault tidy. Five jobs plan changes and apply what passes a fixed rule (see
[What gets applied](#what-gets-applied)); nobody is asked. Every apply is snapshotted first.

| Job | What it changes | Schedule | Model |
|---|---|---|---|
| `propagate` | dated addenda to older notes when a note's decisions change them | every 30 min | Haiku |
| `frontmatter` | missing required keys (opt-in defaults) and tag clean-up | daily | none |
| `reorg` | moving loose notes (vault root, inbox folders) into the right folder | daily, and when a new loose note settles | none |
| `links` | a `## Related` section linking notes that belong together | weekly | Haiku |
| `tags` | tags for notes that have few, so they are easier to search and retrieve | daily | none |

    sh install.sh                        # from a clone of this repo; then starts the set-up
    gardener setup                       # guided set-up; run it again to change anything
    gardener uninstall                   # guided removal

Without the guide (Linux, scripts): `gardener init --vault ~/Vault`, then `gardener up` (terminal 1) and
`gardener schedule install --vault ~/Vault` (terminal 2; `--paused` creates the jobs off).

**Reorg (triage, no LLM).** Needs a `Folder Rules.md` note at the vault root. Without it reorg proposes nothing. It lists the allowed
destinations and may describe them; a `## Never move` section lists folders that are never a source or a destination:

    ## Folders
    - Projects: active work
    - People
    ## Never move
    - Private

Reorg looks at loose notes only: notes in an inbox folder (`inbox`, `unsorted`, `misc`, or `inbox_folders` in `config.json`) and notes
at the vault root, except hubs (linked from 3 or more notes). Evidence for a destination is its wikilinks, its tags
and the folders of its most similar notes in the local index. A move is proposed only when one folder holds at least
0.6 of at least 1.0 unit of evidence, at most 10 per run, most confident first.
A proposed move is applied only if it also meets the stricter [rule](#what-gets-applied).
Recently edited notes are skipped. These thresholds are built in. Nothing leaves the machine.

**Tags (no LLM).** `gardener run tags --vault ~/Vault`. Notes with fewer than 2 tags get proposals; only tags
the vault already uses are suggested: the vocabulary is whatever it uses (a tag on 3 or more notes), nothing is ported or invented from outside.
A tag is proposed only when two signals agree and together reach 0.6: the share of tagged notes in the same
folder that carry it, its name in the title or (twice or more) the text, co-occurrence with the note's own tags, and the tags of its
nearest notes in the local index. No new tag is ever invented. Useless tags (`notes`, `misc`, `general`, `todo`, `draft`, `untitled`,
`temp`...) are never proposed even if the vault uses them; listing one in `Tag Taxonomy.md` overrides that. One proposal per note and tag. At most
25 notes and 3 tags per note per run, most confident first. Tags are added to frontmatter `tags` only (byte-exact,
existing tags kept; a note whose tags YAML would coerce, like `yes` or `null`, is skipped). `tag_blocklist` (config.json) lists tags never proposed.

**Tag clean-up and the taxonomy note.** The same job merges duplicate tags: ones that differ only by plural or hyphenation
(`meeting`/`meetings`, `machine-learning`/`machinelearning`) become `rename_tag` proposals toward the most used one, one per note,
at most 100 a run. Only frontmatter `tags` are rewritten; an inline `#tag` in the
body is left alone. An optional `Tag Taxonomy.md` at the vault root (`tag_taxonomy_note` in config.json) overrides what is learned:

    ## Tags
    - kubernetes (k8s, kube): container orchestration
    - postgres
    ## Never use
    - misc

Listed tags count as vocabulary however rarely used, listed aliases are renamed to their tag, and tags under Never use are never
proposed (existing uses are not removed). You write this note; Gardener only reads it, on every run. A plural merge (`rails` to `rail`) is a
guess and is skipped unless the note lists it.

Run any job by hand with `gardener run <job>`.

## Search: SQLite (FTS5 + sqlite-vec), the only backend
Ollama with `nomic-embed-text` is required: `gardener doctor` fails and `gardener run` stops without it.
`sqlite-vec` is a core dependency. Gardener builds and refreshes its own index (default `~/.gardener/index.db`, outside the
vault, incremental by content hash) before planning. Semantic signal: local Ollama (`ollama pull nomic-embed-text`,
`ollama_url` defaults to `http://localhost:11434`); if Ollama goes down during a scheduled run the index falls back to FTS5-only and retries on
the next run. Pre-flight checks all of this. (`search_backend="local"` is an in-memory test double, not a supported mode.)

**Searching it yourself:** `gardener query "tax form 2025" [--limit 10] [--tag project] [--json]`. `--tag` (repeatable, all
must match) keeps only notes carrying the tag; a parent tag also matches its nested ones (`project` finds `project/alpha`). Hybrid (BM25 plus nearest
chunks, merged by reciprocal-rank fusion); if Ollama can't embed the query it falls back to keyword-only and says so on
stderr. It covers the whole vault, `archive/` included. Every hit has a `snippet` to show: the matching words in context, or for a
meaning-only hit the start of the passage that matched. `--json` also has `passage`, the chunk (about 800 characters) that matched by
meaning. Passages are stored in the index (a table filled from the notes already indexed the first time a writer opens an older index, no
re-embedding); a read-only opener of an older index still searches, with no passages.

**Changes you direct from the chat** (`gardener/userwrite.py`, no UI yet). `stage_change` checks a proposed create / replace / delete (a relative `.md` path outside hidden folders, no symlink, a file that round-trips byte for byte, under 200,000 characters), writes the new text content-addressed under `~/.gardener/imports/chat/`, and returns the diff to show. `approve` binds the person's approval to a digest of (operation, path, the bytes the model read, the bytes to write). `apply_user_changes_activity` (write queue) then takes the vault lock, snapshots (`before/after batch N [chat-<id>]`, so `gardener undo` works), and `apply_user_change` re-checks everything against the file as it is now: an edit since the proposal gives `skipped:changed_since_proposal`, a different text `skipped:not_approved`, a clash of file names `skipped:stem_collision`. Create never replaces a file; replace keeps a note's BOM and line endings; delete moves the note to `.trash/` (not searched, not snapshotted). A delete and a create with the same file name cannot share a batch (undo would read them as a move). Nothing is recorded in the decision store, so undoing a chat change never stops an automatic proposal.

**Reranking.** `rerank.Reranker` asks a Haiku-class model to score the best 20 hits 0-3 by meaning (it sees the query, titles and matching passages, and returns only scores; unknown ids are ignored, ties keep search order, any failure or `"claude": false` keeps the search order). The `mcp` plugin's `search_notes` uses it; the web page does not (it searches as you type). On a 40-question set from a real vault it raised MRR from 0.78 to 0.96 and nDCG@10 from 0.82 to 0.97.

**Ranking signals and `gardener eval`.** Each note also stores a date (frontmatter `updated`, `date` or `created`, else the file's modification
time) and its links. `search.Weights` (built into `gardener/query.py`, not settings) can lift recent notes (`recency`, halving every
`half_life_days`) and notes linked to or from the best few hits (`link`); both are 0 (off) until an evaluation shows they help. `gardener eval`
scores search against questions you keep in `~/.gardener/eval/queries.jsonl` (one JSON object per line: `id`, `query`, `expected` paths,
`status` `proposed` or `confirmed`, optional `tags`, `folder`): recall@5, recall@10, MRR and nDCG@10 on a private copy of the index, with a quarter of
the questions held out. `--sweep` tries the weights on the rest and reports the held-out quarter; `--include-proposed` also counts rows you have
not confirmed; `--rerank` also scores the Claude reranker. Questions match on the note's file name, so a note the gardener moves keeps being the answer. It never changes the index or the vault and prints no note text. Keep that file out of the repository: it is about your notes.

**Tags and relatedness.** Link candidates get a boost of up to 0.15 for shared tags, weighted by rarity (a tag on every note counts for
nothing, two notes sharing a rare tag score high), shown as `tags` in a link proposal's reason. It is a boost on top of the other signals,
so notes without tags score exactly as before. Tagging more notes (the `tags` job) therefore also improves link suggestions.

## Claude
Claude is on unless you say no: `gardener setup` asks (Enter means yes) and records `"claude": true` or `"claude": false` in `config.json`.
A missing key means on; a config that cannot be read, or holds anything but true or false, counts as off. Without a working credential nothing is sent
and the Claude jobs fail or stay disabled. With it on, any note can be sent to the Anthropic API.

## Claude link judging
`gardener run links` has Claude judge each suggested link, as the weekly `gardener-links` schedule does. Judging always uses one Message Batch
(50% price, usually done within an hour, 24h max) with a request per source note; the workflow polls on durable timers
(`batch_poll_minutes`) and gives up (and cancels the batch) after `batch_max_wait_hours`.
Proposals need a judged value >= `llm_min_value` (default 4 of 5) to survive. Run a worker that holds credentials:
`gardener worker` (the default role also serves the LLM queue). Background services do not see your shell's variables. Credentials, first found wins: `ANTHROPIC_API_KEY`,
`~/.gardener/anthropic_api_key` (the key and nothing else), an `ant auth login` profile. Per note, only titles, tags and the first 700 chars of each note are sent; a failed, refused or
expired request keeps that note's heuristic proposals tagged "(unjudged)", which are never applied and are judged again next run. Empty
`llm_model` keeps everything local, so no links are applied. A link Claude does not keep is not planned again for 90 days.
The verdict cache (`~/.gardener/verdicts.db`) remembers every judged (source, candidate) pair, kept or
rejected. Only new or changed pairs are sent next run; editing either note's excerpt, changing the model or the
prompt re-judges automatically, entries expire after 90 days, and failed or expired requests are never cached.

## Frontmatter clean-up and change propagation
`gardener run frontmatter` adds missing keys that have a default (`frontmatter_defaults` in config.json, skipped in
`frontmatter_no_default_folders`) and normalizes `tags`. All vault writes are byte-exact (`gardener/rawio.py`).

`gardener run propagate`: the first run only records a baseline; later runs find new or
edited notes, have Claude extract each one's decisions, search for older notes they affect, and write a dated
`> [!update]` addendum (placed before a trailing `## Related`) plus `updated` / `lifecycle` (`stale` | `superseded`) /
`superseded_by` frontmatter. `status` is deliberately not used: vaults often use it for something else (e.g. `unread`).
Per changed note, Gardener sends the Anthropic API its first 4000 chars plus, for each of up to 8 candidates, a 300-char
intro and up to 1800 chars of the passages most related to it (at most about 20,800 chars per changed note). Gardener's own
addenda never count as changes. A failed note is retried next run, as is one whose addendum was held back by the per-run cap, a halted apply or an
edit to the target; applied addenda are idempotent (marker comment). An addendum below its floor is not retried until the source note changes.

## Running it
```
gardener up                                              # Temporal dev server if needed, and the worker
gardener doctor --llm                                    # what is missing, and how to fix it
gardener run propagate --vault ~/Vault --preview         # checks first, then shows what it would do (calls the API)
gardener history log                                     # what changed
```
`TEMPORAL_ADDRESS` overrides `localhost:7234`, Gardener's own server (UI: `localhost:8234`).
`--home` (default `~/.gardener`) holds the SQLite index, verdict cache, propagation state and git snapshots; none of it
lives in the vault. Propagation addenda go at the end of the section Claude names (falling back to before `## Related`).
Propagation's candidate floor is 0.35x the link-planning `min_score`: Claude is the precise filter there, so recall matters.

## Limits
- Propagation skips notes edited within the last 10 minutes and handles at most 20 changed notes per run (`--quiet-minutes`, `--max-notes`).
- Frontmatter defaults are opt-in (`--fm-default status=current`); without one, no key is added.
- A change is skipped at apply time (`skipped:changed_since_plan`) if its note was edited after planning.

## What gets applied
Each run decides every proposal. It is applied when its action is in `actions`, it passes its safety condition and it
reaches its floor. Otherwise it is skipped and logged, and looked at again on a later run (an addendum below its floor is the exception: its
source change counts as handled).

Each change is made once. What was applied, or what you undid, is not made again, so putting a note back by hand sticks too; `history release`
allows it again. This is remembered by the note's path. Once a run finds the note gone (deleted or renamed), what was applied to it is forgotten,
so a new `Untitled.md` starts fresh; what you undid at a path is kept, and so is the fact that a note was moved out of it. A note you rename by hand is followed: if exactly one new note has the same text (frontmatter, Gardener's own sections and links aside) as one that vanished, what was applied or undone for it carries over to the new name. This needs the text to be unchanged since Gardener last looked, and it does not apply to empty notes. Addenda are different: a later change to a source can add another, unless you undid one for that pair.

Some notes are left alone because nobody would check the result: a tag list that cannot be cleaned without losing characters (`C++`, `R&D`,
emoji), a `tags` block with YAML comments, and anything inside another git repository in the vault (it is not snapshotted either).

With `automation: "off"`, propagation marks nothing as seen, so turning it on loses nothing; the cost is that every run sends the changed notes
to Claude again. Pause `gardener-propagate` if you leave it off for long.

| Action | Floor | Also needs |
|---|---|---|
| `set_frontmatter` | none | |
| `rename_tag` | 0.9 | hyphenation variants and taxonomy aliases score 0.9; a plural guess scores 0.7 |
| `add_tag` | 0.85 | a tag already in use |
| `add_link` | 0.55 | Claude judged and kept it (no API key, no links). Confidence is the lower of the search score and Claude's value |
| `move` | 0.9 | 3 or more units of evidence from 2 or more kinds (links, tags, similar notes): one wikilink is not enough |
| `add_addendum` | 0.5 | the floor is the search score of the older note, not the model's certainty |
| `create_note` | none | a new note from a plugin's import: applied only into an existing or the import folder, never over a file, once per source id |

Keys in `config.json`:
- `actions`: what Gardener may do (default: all seven). `["set_frontmatter", "rename_tag"]` limits it to those two.
- `min_confidence`: per-action floors, e.g. `{"add_link": 0.9, "add_tag": 0.7}`. `gardener history skipped` shows what a floor is holding back.
- `auto_max_per_run` (20): most changes of one action per run; the rest wait for a later run.
- `automation`: `"on"` (default) or `"off"`: plan and log what would be applied, write nothing. It wins over any schedule flag.
- `sync_check` (default true; `gardener setup` sets it from your answer): wait for a quiet period between batches, only needed for a
  vault synced to other devices. With `false` the wait is
  skipped, but a new conflict copy still halts the apply.

## Seeing and reversing
- `gardener history log [--since 7d] [--all]` lists what was applied (`--all` adds what was skipped); `history why <note>` shows the evidence.
- `gardener history skipped`, `history stats`, `history summary`.
- `gardener undo --list`, then `gardener undo <sha>` shows what undoing that batch would do, `--apply` does it (only files still exactly as the batch
  left them; it snapshots first). What it reverses is remembered and not proposed again.
- `gardener history release <key-or-exact-scope> [--dry-run]` (for example `add_tag|tag:ai` or `add_link:Notes/x`; substrings and bare actions are
  refused) forgets an undo or skip.
- `gardener status` also lists problems of the last 7 days: a halted or failed apply, notes indexed without embeddings.

## Imports (plugins)
See [plugins.md](plugins.md). `gardener import <source> [--since DATE] [--preview]`, schedule `gardener-import-<source>`, and
`config.json` keys `plugins` and `import_folder` (default `Meetings`).

## Durable state and config (`~/.gardener/`)
`index.db` (search index, disposable), `verdicts.db` (judge cache), `state.db` (propagation baseline, what was applied, skipped and undone,
problems), `snapshots.git`, and `config.json`. Keys: `vault`, `claude`, `plugins`, `frontmatter_defaults`, `frontmatter_no_default_folders`, the keys above,
`inbox_folders`, `tag_taxonomy_note` and `tag_blocklist`. It is read when each run starts (and by the watcher on each use), so edits
apply without reinstalling anything; flags add to it.
The search index covers every note except `.obsidian`, `.git` and `.trash` (archived notes stay searchable); planners also skip `archive/` and `Memory/` (the chat agent's memories: notes you can read and edit, searched like any note; see `gardener/memory.py`). `gardener up` and the
`temporal` service keep the server's database here too (`temporal.db`), so runs survive a reboot.
Deploying workflow code changes: pause the schedules, wait until nothing is running, restart the worker, unpause.

## Running unattended
- **Services (macOS launchd, Linux systemd):** `gardener setup` installs them. By hand: `gardener service plist` previews, `install` writes
  `~/Library/LaunchAgents/com.gardener.*.plist` (Linux: `~/.config/systemd/user/gardener-*.service`, started with `systemctl --user`; run
  `loginctl enable-linger $USER` once to keep them running after logout) for Temporal (ports 7234 and 8234, 127.0.0.1 only), the worker and the services of
  plugins that are on; they start at login and restart on crash, logs in `~/.gardener/logs/`. The rest is opt-in: `--only watcher` (macOS also `ollama`,
  `keepawake`). Stop copies started by hand first. `status` / `uninstall` manage them.
- **Ollama:** the `ollama` service runs `ollama serve`, so embeddings survive a reboot (stop a hand-started `ollama serve`, or quit the Ollama
  app, first: both use port 11434). If embedding fails during a run, notes are indexed without vectors, retried next run, and `gardener status`
  reports it.
- **Watcher:** the `watcher` service polls the vault every 30 s. When a new loose note (vault root or an inbox folder) has been unchanged for
  2 minutes it triggers the `gardener-reorg` schedule once, so triage happens when a note arrives instead of at the next daily run. Reorg
  re-indexes first, so the new note has embeddings (if the index is locked or broken, reorg plans with the index as it is). The watcher needs an
  explicit vault: `gardener service install --only watcher --vault ~/Vault`; without `--vault` it is left out. If an earlier reorg run
  is still planning the trigger is queued (BUFFER_ONE) rather than dropped. A note counts as handled only once Temporal accepted the
  trigger; failures retry with backoff (30 s doubling to 10 min). An unmounted vault is never baselined. If your rules note is not `Folder Rules.md`, pass `--rules-note` to `gardener run`, `gardener schedule install` and `gardener service install` alike.
- **Keep awake:** the `keepawake` service runs `caffeinate -s`, which stops the Mac sleeping on AC power. Schedules only fire while the Mac
  is awake (they catch up after waking). On battery it still sleeps. Remove with `gardener service uninstall --only keepawake`.
- **Stop applying:** `gardener stop` lets the batch being written finish and applies no more; what was applied stays (`gardener undo --list`), the rest is left for a later run.
- **Schedules:** `gardener schedule install --vault ~/Vault` creates `gardener-propagate` (30 min), `gardener-frontmatter`
  (daily), `gardener-reorg` (daily, no LLM), `gardener-tags` (daily, no LLM) and `gardener-links` (weekly). New ones start **enabled**; propagate and links call the
  Anthropic API on vault content and start enabled only if Claude is turned on and the credential works. `--paused` creates them all off; `disable` and `enable`
  change one. An enabled schedule changes notes by itself. A job never runs twice at once. After the Mac sleeps, only runs missed in the last hour are made up.
  Each run except frontmatter re-indexes first, so deleted notes leave search; every run reads `config.json` as it is at that moment.
- **Snapshots:** if git fails, the snapshot step writes a zip of the vault to `~/.gardener/snapshot-zips/` instead, so an apply never runs unprotected.


## Known behaviours
- **One batch at a time:** applies and `gardener undo` take a lock next to the snapshot repo, so runs that finish together queue up.
  If the worker dies in the middle of a batch *and* another run's batch goes in before the retry, the changes made before the crash
  are in the snapshots but `gardener undo` will not reverse them; restore those notes with `git --git-dir ~/.gardener/snapshots.git`.
- **Undo is per batch** (up to 5 changes), and a file changed again since the batch is left alone. Undo the newest batch first.
- Without Ollama, a move needs both links and tags that point to the same folder, so few notes are moved.
- Two newer notes can each propose an addendum to the same older note; both are added. If they disagree about its status, the frontmatter from
  the first one stays.
- A move's confidence is the share of evidence pointing at the destination, not a probability.
- `gardener run` applies what passes (with a snapshot before and after); `--preview` writes nothing.
- Gardener's own notes (`Folder Rules.md`, `Tag Taxonomy.md`, and `system_notes` in config.json) are never proposed for frontmatter changes.
