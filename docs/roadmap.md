# Roadmap

What Gardener gets next: notes from Wispr Flow. Nothing here is built or promised. Below are the goal, what the owner has decided,
the design, phases that could each be one small pull request, how to tell it works, risks, and what is still open.

**Recommendation** marks a choice proposed here, to confirm before any code. **Unverified** marks something nobody has checked yet.
Statements about the current code were checked against `main` on 2026-12-13, and Wispr Flow facts
against Wispr's own repository and docs, on the same day.

The rules in [AGENTS.md](../AGENTS.md) hold for all of it: notes under `no_llm_folders` are never sent to the Anthropic API and never
changed, only what passes the rule is written, under `snapshot.vault_lock` and snapshotted, an LLM only proposes, a change to what
running workflows do is guarded with `workflow.patched` or deployed when nothing is running, and tests use temp folders and fakes,
never a real vault, `~/.gardener`, Wispr account or running server.

## Notes from Wispr Flow

**Goal.** A scheduled Temporal job that watches Wispr Flow for new meeting notes, writes each one into the
vault once, and leaves tagging and filing to the existing jobs, so notes arrive and settle over time without anyone running anything.

**Decided (2026-12-13).**
- Your own meetings only. Scratchpad notes may come later; meetings shared with you are left out.
- One note per meeting, with the summary and the full transcript.
- Notes land in `Meetings/`, which is added to `inbox_folders` (default `inbox`, `unsorted`, `misc`) so that `reorg` can file them.
- The first run goes back 30 days.
- **No sorting by hand.** Every imported note gets every job (frontmatter, tags, links, filing, `propagate`) without the owner doing
  anything. A meeting that fits no folder stays in `Meetings/`, tagged and linked: that is its home, not a queue to clear.
- Imported notes are sources for `propagate`, so decisions made in a meeting reach related older notes. That sends meeting text to
  Anthropic.

**Transcription.** Wispr Flow's Notetaker already transcribes meetings; Gardener fetches the transcript and summary and does not process
audio. Wispr's developer API ([api-docs.wisprflow.ai](https://api-docs.wisprflow.ai/introduction)) converts audio that you send into
text, with its own key and billing; it is not needed here (non-goal), and dictation history was not among the tools listed below.

**Scope:** sign-in, a read-only client, the import job, a `create_note` action, and how imported notes get tagged and filed.
**Non-goals:** writing anything back to Wispr, updating a note after import, importing audio, scratchpad notes and shared meetings.

**What we know about getting the data (checked 2026-12-13).**
- Wispr's official repository [Wispr-AI/wispr-flow-plugin](https://github.com/Wispr-AI/wispr-flow-plugin) names the server
  `https://api.wisprflow.ai/connect/mcp`: a remote MCP server, signed in with your Wispr Flow account (OAuth), no API key. It needs
  Notetaker with Cloud Sync on for meetings and transcripts; enterprise admins must enable it; HIPAA-covered accounts cannot use it.
- That README says access is read-only. The Wispr Flow connector offered in Claude today also lists tools that write (`add_to_meeting_notes`,
  `edit_meeting_notes`, `create_folder`, `rename_folder`, `add_meeting_to_folder`, `edit_memory` and more). So assume the server can
  write, and let Gardener call only an allowlist: `search_meetings` and `get_meeting`.
- From those tools' descriptions: `search_meetings` pages newest-modified first; its `since`/`until` filter by when a meeting started, not
  when it changed; results include meetings shared with you (`shared=true`, with an `owner`) and a `has_transcript` flag; paging stops at
  1,000 results. `get_meeting` returns the summary whole and notes and transcript in ranges of at most 40,000 characters, with an offset
  to continue.
- Wispr's developer docs list no endpoint for reading meetings or notes; the MCP server is the only documented route.
- **Unverified:** whether a client like Gardener can register and gets a refresh token that keeps working unattended, and for how long;
  rate limits; whether results carry a modified time; whether tool names and fields stay stable (MCP tools are not a versioned API).
- Not recommended: reading the desktop app's local files, which are undocumented and can change with any update.

**Design.**
- **A new job, `import`:** a mode of `ReorgPlanWorkflow`, so it uses the same decide, apply and log path, and a schedule
  `gardener-import` in `schedule.PLANS` (every 30 minutes, created paused until `gardener wispr login` has worked). Its fetch activity
  runs on `gardener-llm`, the queue for anything that calls an outside API. The client uses the official `mcp` Python package, a new
  pinned dependency (**Unverified** that its OAuth support suits an unattended worker). The token is a second secret, kept in
  `~/.gardener/wispr_token.json`, readable by the owner alone.
- **What is new:** meetings that started in the last N days (`search_meetings`, `sort: "start"`, `since`), minus shared ones, minus ids
  already imported, minus any without a summary or that ended less than a few hours ago (the summary may still change). This needs no
  modified time.
- **No note text in workflow history:** the activity writes each finished note to `~/.gardener/imports/<id>.md`, outside the vault, and
  returns proposals that carry only the id, the target path and the file's hash.
- **The note:** frontmatter (`source: wispr-flow`, `wispr_id`, `date`, attendee names), then the summary, then the transcript. All Wispr
  text is made inert first, like Claude's addenda: no embeds, HTML, code or live links, so a transcript cannot run a plugin or load a
  remote image. `propagate.safe_addendum` also cuts text to 1,500 characters (`MAX_ADDENDUM`), so it needs a variant without the cap.
  The file name holds the date and a short id, so two meetings with the same title do not collide.
- **The rule:** `create_note` joins `decisions.ACTIONS`, with a safety condition instead of a confidence floor: the target is inside the
  import folder, not private (`privacy.is_hidden`), does not exist, the staged file still has its hash, and the id is not in the ledger.
  `auto_max_per_run` (20) already caps it per run, so a first backfill also arrives over several runs.
- **Writing:** `apply_create_note`, registered in `activities._apply_one`, writes with `rawio.write_atomic` and refuses an existing
  file. It runs inside `apply_snapshotted_batch_activity`, so under `vault_lock` with snapshots before and after.
- **Imported once:** a new `imports(source, source_id, path, ts)` table in `state.db`, written when the note is created. A path-keyed
  decision is not enough: `DecisionStore.forget_gone` forgets what was applied to a note that is gone, so a note you deleted or moved by
  hand would come back. The ledger is never forgotten by itself.
- **Undo:** `gardener undo` already deletes a file its batch added if it is unchanged, and records the undo; the ledger keeps it away.
- **All jobs, straight after the import.** When notes were created, the import run then does, for those notes: re-index, frontmatter,
  tags, links, filing, `propagate`. In that order, because tags and links are the evidence that filing uses. It does not wait for the
  daily or weekly schedules, and each change still passes the rule, is snapshotted and can be undone.
- **Why the jobs as they are would not do it (checked):** `tags` proposes only when two signals agree on a tag the vault already uses.
  `reorg` uses no model: it needs `Folder Rules.md` and a move needs 3 units of evidence from 2 kinds (wikilinks, tags, similar notes),
  and a new transcript has no links or tags. `links` runs weekly. If the watcher runs, it triggers `reorg` 2 minutes after a note
  appears, before `tags` has run.
- **Claude files what the rules cannot:** for an imported note still without tags or still in `Meetings/`, one request asks Claude to
  choose a folder from `Folder Rules.md` (or none) and tags from the vault's existing tags. Code checks that both are on those lists and
  applies a confidence floor, so Claude still only proposes. Its confidence is its own estimate, not a measurement: a wrong choice is
  undone with `gardener undo` and not repeated. A meeting already filed is not moved again.
- **What it needs once:** `Folder Rules.md` listing the folders (with a line on what belongs in each, which is what Claude reads), and
  `Meetings` in `inbox_folders`. `doctor` reports either one missing.
- **Claude jobs' input:** `propagate` sends the first 4,000 characters of an imported note, so in a long meeting only what is in them
  reaches older notes: the summary comes first. The filing request sends the title, summary and attendee names.

**Phases.**
- **1. Sign-in test, no vault writes.** `gardener wispr login` and `gardener wispr list` (ids, titles, dates of your own meetings). Run
  `list` again after the access token has expired to learn whether unattended use works. Tests with a fake MCP server: a tool outside
  the allowlist is refused by the client.
- **2. The `create_note` action, without Wispr.** Rule, applier, ledger and undo, fed from a staged file. Tests: refuses an existing
  target, a private target and a changed staged file; after delete, hand move or undo the note is not created again; undo deletes it;
  snapshots are taken; the golden test is unchanged (no planner changes).
- **3. The import job.** Fetch, stage, propose; the `gardener-import` schedule; a step in `gardener demo` with a fake Wispr. Tests:
  shared and unfinished meetings are skipped; the per-run cap holds; the recorded workflow history contains no transcript text; embeds,
  HTML and URLs in a transcript arrive inert; a recorded history added to `tests/test_replay.py`.
- **4. All jobs after import.** The import run chains the jobs for its new notes, with Claude's folder and tag choice. Tests with a fake
  client: a folder or tag not on the lists is never applied; a private folder is never chosen; the order is kept; an undone move or tag
  is not repeated. On the demo vault, every imported note ends up tagged, and filed or deliberately left in `Meetings/`.
- With phase 3: [SECURITY.md](../SECURITY.md) (the second secret; transcripts enter the vault and the Claude jobs' input like any note), the
  README and the jobs table in [reference.md](reference.md).

**Done when** a new meeting arrives in the vault within one schedule interval of its summary being final, is tagged, linked and filed
by the same run with nothing for you to do, appears once, stays
deleted or moved when you do that, can be undone, and the job has run unattended for a week without signing in again.

**Risks.** The sign-in stops working and imports stop silently: `gardener status` and `doctor` must report it. Wispr changes its tools.
Transcripts hold other people's words and can be sensitive. A transcript can contain instructions that reach Claude through `propagate`.

**To decide.** How long after a meeting to wait (a few hours is proposed), and how often the job runs once the sign-in test shows what
Wispr allows.
