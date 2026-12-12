# Obsidian Gardener: reference

The full reference. New here? Start with the [README](../README.md) and `gardener demo`. Every `gardener <command>` below is also
available as `python -m gardener.<module>`.

Plain Temporal (Python) workflows that keep an Obsidian vault tidy. Five jobs plan changes; nothing is written to the vault until you
approve it (in Slack or the CLI), unless you opt in to `auto_approve` for specific mechanical actions (see below); every apply is snapshotted first.

| Job | What it proposes | Schedule | Model |
|---|---|---|---|
| `propagate` | dated addenda to older notes when a note's decisions change them | every 30 min | Haiku |
| `frontmatter` | missing required keys (opt-in defaults) and tag clean-up | daily | none |
| `reorg` | moving loose notes (vault root, inbox folders) into the right folder | daily, and when a new loose note settles | none |
| `links` | a `## Related` section linking notes that belong together | weekly | Haiku |
| `tags` | tags for notes that have few, so they are easier to search and retrieve | daily | none |

    pipx install .                       # from a clone of this repo (or: uv tool install . / pip install .)
    gardener init --vault ~/Vault        # then: gardener up   (terminal 1),   gardener run tags   (terminal 2)
    gardener schedule install --vault ~/Vault      # optional: all schedules, created paused

**Reorg (triage, no LLM).** Needs a `Folder Rules.md` note at the vault root. Without it reorg proposes nothing. It lists the allowed
destinations and may describe them; a `## Never move` section lists folders that are never a source or a destination
(`no_llm_folders` are always excluded too):

    ## Folders
    - Projects: active work
    - People
    ## Never move
    - Private

Reorg looks at loose notes only: notes in an inbox folder (`inbox`, `unsorted`, `misc`, or `inbox_folders` in `config.json`) and notes
at the vault root, except hubs (linked from `reorg_hub_backlinks`=3 or more notes). Evidence for a destination is its wikilinks, its tags
and the folders of its most similar notes in the local index. A move is proposed only when one folder holds at least
`reorg_min_confidence` (0.6) of at least `reorg_min_evidence` (1.0), at most `reorg_max_moves` (10) per run, most confident first.
`reorg_quiet_minutes` skips notes edited recently. All of these can be set in `config.json`. Nothing leaves the machine.

**Tags (no LLM).** `python -m gardener.run tags --vault ~/Vault`. Notes with fewer than `tag_min_tags` (2) tags get proposals; the
vocabulary is whatever the vault already uses (a tag on `tag_min_uses`=3 or more notes), nothing is ported or invented from outside.
A tag is proposed only when two signals agree and together reach `tag_min_confidence` (0.6): the share of tagged notes in the same
folder that carry it, its name in the title or (twice or more) the text, co-occurrence with the note's own tags, and the tags of its
nearest notes in the local index. A word that recurs in `tag_new_min_notes` (3) or more titles (but not most) may become a new tag, at
most `tag_max_new_tags` (5) a run. Useless tags are filtered out: stop words, generic words (`meeting`, `draft`, `update`, `overview`,
months, weekdays...), bare numbers, and any word that appears in the text of more than 40% of notes. A small set of throwaway tags
(`notes`, `misc`, `general`, `todo`, `draft`, `untitled`, `temp`...) is never proposed even if the vault uses it. Listing a tag in
`Tag Taxonomy.md` overrides all of this for that tag. One proposal per note and tag, grouped as "add #tag", so one decision covers every note that gets it;
a rejected one is never proposed again. At most `tag_max_notes` (25) notes and `tag_max_per_note` (3) tags per run, most confident
first, so a backlog drains over several approved runs. Tags are added to frontmatter `tags` only (byte-exact, existing tags kept; a note whose tags YAML would coerce, like `yes` or `null`, is skipped).
Brand-new tags are never auto-approved; existing ones can be, if you opt in to `add_tag` (see below). Slack rows and the CLI both name the tag ("add #tag"). Notes under `no_llm_folders` are neither sources nor targets. `tag_blocklist` (config.json) lists tags never proposed.

**Tag clean-up and the taxonomy note.** The same job merges duplicate tags: ones that differ only by plural or hyphenation
(`meeting`/`meetings`, `machine-learning`/`machinelearning`) become `rename_tag` proposals toward the most used one, one per note,
grouped as "rename #old -> #new" (at most `tag_max_renames`=100 a run). Only frontmatter `tags` are rewritten; an inline `#tag` in the
body is left alone. An optional `Tag Taxonomy.md` at the vault root (`tag_taxonomy_note` in config.json) overrides what is learned:

    ## Tags
    - kubernetes (k8s, kube): container orchestration
    - postgres
    ## Never use
    - misc

Listed tags count as vocabulary however rarely used, listed aliases are renamed to their tag, and tags under Never use are never
proposed (existing uses are not removed). If the note does not exist and the vault has at least 5 tags in use, one proposal offers to
create it from what the vault uses (rejecting it is remembered; an existing note is never overwritten). It is read on every run.

Modes: `ReorgInput(mode="reorg"|"links"|"frontmatter"|"propagate"|"tags")`. Approve with `python -m gardener.approve yes <wf>-approve "link:*"`. Search is always the SQLite backend (below).

## Search: SQLite (FTS5 + sqlite-vec), the only backend
`sqlite-vec` is a core dependency. Gardener builds and refreshes its own index (default `~/.gardener/index.db`, outside the
vault, incremental by content hash) before planning. Semantic signal: local Ollama (`ollama pull nomic-embed-text`,
`ollama_url` defaults to `http://localhost:11434`); if Ollama is down the index falls back to FTS5-only and retries on the
next run. Pre-flight checks all of this. (`search_backend="local"` is an in-memory test double, not a supported mode.)

**Searching it yourself:** `python -m gardener.query "tax form 2025" [--limit 10] [--tag project] [--json]`. `--tag` (repeatable, all
must match) keeps only notes carrying the tag; a parent tag also matches its nested ones (`project` finds `project/alpha`). Hybrid (BM25 plus nearest
chunks, merged by reciprocal-rank fusion); if Ollama can't embed the query it falls back to keyword-only and says so on
stderr. It covers the whole vault, `archive/` and the never-send folders included. **`--redact` drops every hit under
`no_llm_folders` (titles too) and must be used whenever the output may reach Claude or any other outside service.**

**Tags and relatedness.** Link candidates get a boost of up to 0.15 for shared tags, weighted by rarity (a tag on every note counts for
nothing, two notes sharing a rare tag score high), shown as `tags` in a link proposal's reason. It is a boost on top of the other signals,
so notes without tags score exactly as before. Tagging more notes (the `tags` job) therefore also improves link suggestions.

## Claude link judging (Phase 2)
Set `llm_model="claude-haiku-5-5"` on a `mode="links"` `ReorgInput`. Judging always uses one Message Batch
(50% price, usually done within an hour, 24h max) with a request per source note; the workflow polls on durable timers
(`batch_poll_minutes`) and gives up (and cancels the batch) after `batch_max_wait_hours`.
Proposals need a judged value >= `llm_min_value` (default 4 of 5) to survive. Run a worker that holds credentials:
`GARDENER_ROLE=llm python -m gardener.worker` (control also serves the LLM queue). Credentials: `ANTHROPIC_API_KEY`
or `ant auth login`. Per note, only titles, tags and the first 700 chars of each note are sent; a failed, refused or
expired request keeps that note's heuristic proposals tagged "(unjudged)". Empty `llm_model` keeps everything local.
Verdict cache: set `llm_cache_path=<file outside the vault>` to remember every judged (source, candidate) pair, kept or
rejected. Only new or changed pairs are sent next run; editing either note's excerpt, changing the model or the
prompt re-judges automatically, entries expire after 90 days, and failed or expired requests are never cached.

## Frontmatter cleanup (Phase 3) and change propagation (Phase 4)
`mode="frontmatter"`: adds missing required keys that have a default (`DriftConfig.frontmatter_defaults`, skipped in
`frontmatter_no_default_folders`) and normalizes `tags`. All vault writes are byte-exact (`gardener/rawio.py`).

`mode="propagate"` (needs `state_path`, `llm_model`): the first run only records a baseline; later runs find new or
edited notes, have Claude extract each one's decisions, search for older notes they affect, and propose a dated
`> [!update]` addendum (placed before a trailing `## Related`) plus `updated` / `lifecycle` (`stale` | `superseded`) /
`superseded_by` frontmatter. `status` is deliberately not used: vaults often use it for something else (e.g. `unread`).
Per changed note, Gardener sends the Anthropic API its first 4000 chars plus, for each of up to 8 candidates, a 300-char
intro and up to 1800 chars of the passages most related to it (at most about 20,800 chars per changed note). Gardener's own
addenda never count as changes. A failed note is retried next run; approved addenda are idempotent (marker comment).

## Running it
```
temporal server start-dev                      # or any Temporal server; TEMPORAL_ADDRESS overrides localhost:7233
GARDENER_ROLE=control python -m gardener.worker
python -m gardener.preflight --vault ~/Vault --sqlite-path ~/.gardener/index.db --llm --write ...
python -m gardener.run propagate --vault ~/Vault --apply      # runs pre-flight first, then starts
python -m gardener.approve list <workflow-id>-approve   |   python -m gardener.approve yes <workflow-id>-approve 'addendum:*'
```
`--home` (default `~/.gardener`) holds the SQLite index, verdict cache, propagation state and git snapshots; none of it
lives in the vault. Propagation addenda go at the end of the section Claude names (falling back to before `## Related`).
Propagation's candidate floor is 0.35x the link-planning `min_score`: Claude is the precise filter there, so recall matters.

## Privacy and limits
- `DriftConfig.no_llm_folders` (CLI: `--no-llm-folder Folder`, repeatable): notes under these folders are never sent to the
  Anthropic API, neither as a propagation source/candidate nor in link judging (link proposals touching them are dropped when
  LLM judging is on). Search and indexing stay local and cover everything.
- Propagation skips notes edited within the last 10 minutes and handles at most 20 changed notes per run (`--quiet-minutes`, `--max-notes`).
- Frontmatter defaults are opt-in (`--fm-default status=current`); without one, a missing required key is only reported.
- An addendum is skipped at apply time (`skipped:changed_since_plan`) if its target note was edited after planning.

## Durable state and config (`~/.gardener/`)
`index.db` (search index, disposable), `verdicts.db` (judge cache), `state.db` (propagation baseline, rejected proposals,
decision log, proposals waiting for approval), `snapshots.git`, and `config.json`. Keys: `no_llm_folders`, `frontmatter_defaults`,
`frontmatter_no_default_folders`, `auto_approve`, `slack_channel`, `sync_check`, `inbox_folders` and the reorg tuning keys
`reorg_min_confidence`, `reorg_min_evidence`, `reorg_max_moves`, `reorg_hub_backlinks`, `reorg_quiet_minutes`, `reorg_neighbors`, and the tag keys
`tag_min_tags`, `tag_min_uses`, `tag_min_confidence`, `tag_max_per_note`, `tag_max_notes`, `tag_neighbors`, `tag_new_min_notes`, `tag_max_new_tags`, `tag_max_renames`, `tag_taxonomy_note`, `tag_blocklist`. It is read
when each run starts (and by the Slack bot and watcher on each use), so edits apply without reinstalling anything; flags add to it.
The search index covers every note except `.obsidian`, `.git` and `.trash` (archived notes stay searchable); planners also skip `archive/`. Run the Temporal dev server with its database here too,
so pending approvals survive a reboot: `temporal server start-dev --db-filename ~/.gardener/temporal.db`.
Deploying workflow code changes (approval workflows can stay open for up to 14 days, so "wait until nothing runs" is not a plan):
- `ReorgPlanWorkflow` (planning): pause the schedules, wait for running planners to finish (seconds to minutes), restart the worker, unpause.
  Open `-approve` workflows don't matter for this.
- `ApprovalWorkflow` or `ApplyBatchesWorkflow`: while any `-approve` run is open, guard every new or reordered step with
  `workflow.patched("<id>")` (the retired guards are in git history), or terminate the open approvals (their proposals stay hidden until the
  approval timeout, then come back). Query and signal handlers can change freely.
**Planning and approval are separate workflows.** A planning run (`<id>`) plans, drops anything already rejected or still waiting in an earlier
approval, then starts `<id>-approve` and finishes. That approval workflow posts to Slack, waits for decisions (14 days by default), records them,
applies the approved ones (`<id>-approve-apply`) and posts the result. So an undecided proposal never blocks the next scheduled run, and is never
proposed twice while it waits (pending keys live in `state.db`). If an approval workflow is terminated by hand, its proposals stay hidden until
the approval timeout passes, then come back.
`python -m gardener.approve list <id>-approve` groups identical changes (one decision for "26 notes get X"; `--group` approves a group);
rejected proposals are never proposed again; `approve stats` shows approved/rejected/auto counts per action;
`--auto-approve set_frontmatter` (or `auto_approve` in the config) skips asking for that mechanical action only. Honoured actions:
`set_frontmatter`, `rename_tag`, `add_tag`, `add_link` and `move`. Addenda are model-written prose and are never auto-approved. Never auto-approved whatever you set: brand-new tags, the taxonomy note,
anything touching a `no_llm_folders` note, and an `add_link` the LLM judge did not keep (a run without the judge never auto-applies links). Only at or above a confidence floor (`rename_tag`
0.9, `add_tag` 0.85, `add_link` 0.8, `move` 0.9; `set_frontmatter` has none; overridable with
`auto_approve_min_confidence` in config.json, for example `{"add_link": 0.9}`). Never auto-approved whatever the config says: a brand-new
tag, a link the LLM judge never saw (`(unjudged)`), and the taxonomy note. Nothing is auto-approved unless listed, for example
`"auto_approve": ["rename_tag", "add_tag", "add_link"]`; the apply result in Slack says how many of each kind were applied, and the
snapshot before every batch makes it reversible.
**Auto-reject** is the mirror image, three opt-in mechanisms in config.json (all off by default):
- `auto_reject_below`, per-action confidence floors, e.g. `{"add_link": 0.5, "add_addendum": 0.5, "move": 0.65}`: a proposal below its
  floor is dropped before anyone is asked. It is logged once as *suppressed* but NOT remembered as rejected, so it comes back if its
  score rises. Pick floors from `python -m gardener.approve stats` (its "min conf" column is the lowest confidence you have approved).
- `auto_reject_learn_after: N` (recommended 3): a pattern you keep rejecting (the folder of the note, the tag, the link title, the rename,
  the move destination) with N rejections and no approval stops being proposed. Only your own rejections count (the automatic
  private-folder ones and timeouts do not). A rejection counts once per approval run, so one bulk Reject is one rejection; suppressed
  proposals are not shown again, so only `release` lifts a pattern in practice.
- `reject_expired: true` (and `approval_timeout_days`, default 14): a proposal nobody answers in time is rejected for good and remembered,
  instead of expiring and returning at the next run.
Nothing is silent: when something new is dropped, Slack gets one count-only line ("auto-rejected: 3 add_link (below floor)"),
`python -m gardener.approve suppressed` lists them with the reason, and `python -m gardener.approve release <key-or-exact-scope> [--dry-run]` (for example
`add_tag|tag:ai` or `add_link:Notes/x`; substrings and bare actions are refused) forgets a rejection or suppression so it can be proposed again. Auto-reject runs before auto-approve, so a proposal in both ranges is rejected.

**Keeping automation safe** (all in config.json):
- `automation`: `"on"` (default), `"dry-run"` (log what auto-approve and auto-reject WOULD do, act on nothing; see `approve log`) or `"off"`.
  It wins over any schedule flag, so editing config.json is always enough to stop it.
- `auto_max_per_run` (20): most proposals one run may auto-approve per action; the rest wait for you.
- `auto_spot_check_percent` (10): this share of otherwise auto-approvable proposals still asks you, so precision above the floor keeps being measured.
- `auto_calibrate` (off): an action auto-approves only once YOUR decisions prove it (95% Wilson lower bound on your approval rate, 20+ decisions),
  at no lower than that confidence. `python -m gardener.approve calibrate` shows the table. Moves also need evidence: 3+ units from 2+ kinds.
- Audit: `approve log [--since 7d] [--all]` lists every automatic action (path, confidence); `approve summary` counts them; the weekly
  `gardener-summary` schedule posts one count-only Slack line. `approve why <key-or-note>` shows the evidence, score, scopes and review
  behind any proposal. Planner evidence is numbers only, never note text.
- Undo: `python -m gardener.undo --list`, then `python -m gardener.undo <sha>` shows what undoing that batch would do, `--apply` does it
  (only files still exactly as the batch left them; it snapshots first, so it can itself be undone).
- `review_rejections` (off): the `gardener-review` schedule / `approve review` has an LLM annotate YOUR rejections with a likely gap
  (weak signal, generic tag, wrong scope...) and a suggestion. Advice only, shown by `approve why`, never sent to Slack except as a count.
  It sends titles, tags and short excerpts of notes involved, never anything under `no_llm_folders`.
- `search_attributes` (off): runs get `GardenerJob`, `GardenerAction`, `GardenerOutcome` search attributes (the worker registers them),
  so `temporal workflow list --query 'GardenerOutcome="suppressed-floor"'` works.
- `python -m gardener.approve reset <planning-workflow-id>` re-runs a finished planning run from just before its first planning step.
  It refuses while the run or its approval is still open. Usually `python -m gardener.run <mode>` is simpler.

Digest buttons decide exactly the proposals the message displayed (a later arrival is left for the next digest and the reply says so).
Low-confidence rows and brand-new tags show Approve only after you open their Details; brand-new tags have one row each, rows name the
tag, rename or folder, and moves, addenda and new tags always get a row. A plural rename (`rails` to `rail`) is a guess: it scores 0.7 and
always asks. Learning counts a rejection once per approval run (one bulk Reject is one rejection), by value (the tag, rename, link title or
destination), and planners skip already-rejected proposals BEFORE their per-run caps so a backlog drains.
`sync_check` (default true) waits for a quiet period between apply batches, which is only needed for a vault synced by
iCloud/Dropbox. Set it to `false` for a local-only vault: the wait is skipped, but a new conflict copy still halts the apply.

## Slack approvals
Everything waiting, from every job, is one **digest** message in one Slack channel; a newer digest supersedes the previous one (which
becomes a one-line note), so normally only the latest has buttons (best effort; a button decides what matches when clicked, across all open approvals). Proposals are grouped by kind, not by note: one row for all 18 links, one for
tag renames, one for tags, one for frontmatter changes, each with **Approve N / Reject / Details**, and split into "high confidence"
(`digest_high_confidence`, default 0.8) and "needs a look". Two or more high-confidence rows add a top button, **Approve all
high-confidence**. Moves and addenda get their own bulk rows (all moves together, all addenda together, each split by confidence) and the taxonomy note
its own row; none of them is part of the top button, so file moves are always a deliberate click. Addenda rows offer only Reject and Details:
their text is not sent to Slack, so read and approve them in the CLI, where the text is shown. A click decides the
kind in every open approval workflow and refreshes the digest in place. Only titles, short reasons and the metadata change
(for example `set status=current`) are shown, never addendum text or note content. Proposals touching `no_llm_folders` are not shown
at all and are rejected automatically once the post is out.
1. Create a Slack app from a manifest: bot user, bot scopes `chat:write` and `im:write`, `settings.socket_mode_enabled: true`,
   `settings.interactivity.is_enabled: true`. Install it to the workspace, and create an app-level token with `connections:write`.
2. Create a private channel, invite the app (`/invite @<app>`), and put its channel id in `config.json` as `slack_channel`
   (a member id `U...` sends a DM instead; `--slack-channel` overrides per run).
3. Put the tokens in `~/.gardener/slack.env` (chmod 600; `SLACK_*` environment variables win over the file):
   `SLACK_BOT_TOKEN=xoxb-...`, `SLACK_APP_TOKEN=xapp-...`, `SLACK_ALLOWED_USER=U...` (the only user whose clicks count).
4. Run the listener next to the worker: `python -m gardener.slack_bot` (Socket Mode, no public URL). Check everything with
   `python -m gardener.preflight --slack ...`. The listener and worker must be restarted after code changes.
Approving or rejecting from Slack sends the same Temporal `decide` signal as `gardener.approve`; the CLI keeps working.

## Running unattended
- **Services (macOS launchd):** `python -m gardener.service plist` previews, `install` writes `~/Library/LaunchAgents/com.gardener.*.plist`
  for the Temporal dev server (database `~/.gardener/temporal.db`) and the worker; they start at login and restart on
  crash, logs in `~/.gardener/logs/`. The rest is opt-in: `--only slack-bot`, `ollama`, `keepawake`, `watcher`. Stop copies started by hand first. `status` / `uninstall` manage them.
- **Ollama:** the `ollama` service runs `ollama serve`, so embeddings survive a reboot (stop a hand-started `ollama serve`, or quit the Ollama
  app, first: both use port 11434). If embedding fails during a run, notes are indexed without vectors, retried next run, and the run posts
  a count-only warning to Slack.
- **Watcher:** the `watcher` service polls the vault every 30 s. When a new loose note (vault root or an inbox folder) has been unchanged for
  2 minutes it triggers the `gardener-reorg` schedule once, so triage happens when a note arrives instead of at the next daily run. Reorg
  re-indexes first, so the new note has embeddings (if the index is locked or broken, reorg plans with the index as it is). The watcher needs an
  explicit vault: `python -m gardener.service install --only watcher --vault ~/Vault`; without `--vault` it is left out. If an earlier reorg run
  is still planning the trigger is queued (BUFFER_ONE) rather than dropped. A note counts as handled only once Temporal accepted the
  trigger; failures retry with backoff (30 s doubling to 10 min). An unmounted vault is never baselined. If your rules note is not `Folder Rules.md`, pass `--rules-note` to `gardener.run`, `gardener.schedule install` and `gardener.service install` alike.
- **Keep awake:** the `keepawake` service runs `caffeinate -s`, which stops the Mac sleeping on AC power. Schedules only fire while the Mac
  is awake (they catch up after waking). On battery it still sleeps. Remove with `python -m gardener.service uninstall --only keepawake`.
- **Schedules:** `python -m gardener.schedule install --vault ~/Vault` creates `gardener-propagate` (30 min), `gardener-frontmatter`
  (daily), `gardener-reorg` (daily, no LLM), `gardener-tags` (daily, no LLM) and `gardener-links` (weekly), all **paused**. `enable <name>` starts one; propagate and links call the
  Anthropic API on vault content, so enable them deliberately. A scheduled run only plans: proposals go to Slack/CLI and nothing is
  written without approval. Overlap is SKIP for planning only (a run takes seconds to minutes); the wait for approval happens in a separate
  `<id>-approve` workflow, so it never holds the schedule up. Each run re-indexes first and reads `config.json` as it is at that moment.
- **Snapshots:** if git fails, the snapshot step writes a zip of the vault to `~/.gardener/snapshot-zips/` instead, so an apply never runs unprotected.


## Known behaviours
- **One batch at a time:** applies and `gardener undo` take a lock next to the snapshot repo, so runs decided together queue up.
  If the worker dies in the middle of a batch *and* another run's batch goes in before the retry, the changes made before the crash
  are in the snapshots but `gardener undo` will not reverse them; restore those notes with `git --git-dir ~/.gardener/snapshots.git`.
- A decision (approve/reject) is written to the decision log when its approval workflow finishes, not when you click, so `summary`, `stats`,
  learning and the reviewer can lag behind a click for as long as proposals in that approval stay undecided (up to `approval_timeout_days`).
- A plural/singular tag merge (`rails` to `rail`) is a guess: it scores 0.7 and always asks, even with `rename_tag` auto-approved.
- A move's confidence is the share of evidence pointing at the destination, not a probability. One wikilink to one folder is 1.00, so moves
  also need 3+ evidence units from 2+ kinds before they can ever auto-approve.
- Notes under `no_llm_folders` are never proposed for change, never shown in Slack and never sent to an API.
- `gardener approve list|yes|no` work with no id: they act on every open approval (`--all`, `--group <text>` or `prefix*` pick what; a bare `yes` asks you to say what).
- Gardener's own notes (`Folder Rules.md`, `Tag Taxonomy.md`, and `system_notes` in config.json) are never proposed for frontmatter changes.
- `gardener run` applies approved proposals by default (with a snapshot before and after); `--preview` plans without applying.
