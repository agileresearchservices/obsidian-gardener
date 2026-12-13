# Roadmap

What Gardener gets next: notes from Wispr Flow. Nothing here is built or promised. Below are the goal, what the owner has decided,
the design, the phases (commits on one pull request), how to tell it works, risks, and what is still open.

**Recommendation** marks a choice proposed here, to confirm before any code. **Unverified** marks something nobody has checked yet.
Statements about the current code were checked against `main` on 2026-12-13, and Wispr Flow facts
against Wispr's own repository and docs, on the same day.

The rules in [AGENTS.md](../AGENTS.md) hold for all of it: notes under `no_llm_folders` are never sent to the Anthropic API and never
changed, only what passes the rule is written, under `snapshot.vault_lock` and snapshotted, an LLM only proposes, a change to what
running workflows do is guarded with `workflow.patched` or deployed when nothing is running, and tests use temp folders and fakes,
never a real vault, `~/.gardener`, Wispr account or running server.

## Notes from Wispr Flow

**Goal.** Meetings recorded by Wispr Flow appear in the vault, already in the right folder, tagged and linked, with nothing to sort by
hand: the history once, in bulk, and new meetings from then on. Temporal runs all of it.

**Decided (2026-12-13).**
- Your own meetings only. Scratchpad notes may come later; meetings shared with you are left out.
- One note per meeting, with the summary and the full transcript.
- **No inbox.** A note is created straight into the folder where it belongs. One that fits no folder lives in `Meetings/`, which is a
  home, not a queue.
- **No sorting by hand.** Every imported note gets every job (frontmatter, tags, links, filing, `propagate`).
- **An initial bulk import, then scheduled maintenance.** The bulk import goes back 30 days unless you ask for more.
- **Temporal** runs the import and every job after it. Only the browser sign-in is a plain command.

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

*One workflow, two ways to start it.* `WisprImportWorkflow` lists meetings, fetches them in batches of 20, files, tags and creates the
notes, then runs the follow-on jobs as child workflows. Activities that call Wispr or Claude run on `gardener-llm`. The client uses the
official `mcp` Python package, a new pinned dependency. The token is a second secret, `~/.gardener/wispr_token.json`, readable by the
owner alone.
- **Initial bulk:** `gardener wispr import --since DATE` (default 30 days ago). `--preview` first says how many meetings it would import.
  It works through date windows (`search_meetings` stops paging at 1,000 results), carries on in a new run of itself so that history
  stays small, and can be stopped and started again: what is already imported is skipped. Each batch is one snapshot, so it can be
  undone on its own. Recommendation: send its Claude requests as a Message Batch, at half the price.
- **Ongoing:** a schedule `gardener-import`, every 30 minutes, created paused until sign-in works. Each run looks back 7 days, or to the
  last successful run if that was longer ago, so a late summary or a few days with the computer off loses nothing.
- **Maintenance:** imported notes are ordinary notes, so the scheduled `frontmatter`, `tags`, `links`, `reorg` and `propagate` jobs keep
  looking after them like any other.

*Which meetings.* Your own, not yet imported, with a summary, ended a few hours ago (the summary may still change). `get_meeting` gives
long notes and transcripts in ranges of 40,000 characters, so the fetch reads until there is no more.

*Folder and tags, chosen before the note exists.* For each meeting one request gives Claude the title, summary, attendee names, the
vault's folders (with their lines from `Folder Rules.md` if there is one; it is not required) and the tags already in use. Claude
chooses one folder or none, and some tags. Code accepts only what is on those lists, never a private or `## Never move` folder, and
uses `Meetings/` when the choice is missing or below the confidence floor. Claude only proposes. Its confidence is its own estimate:
a wrong choice can be undone, and a note you move by hand stays where you put it.

*The note:* frontmatter (`source: wispr-flow`, `wispr_id`, `date`, attendees, tags), the summary, then the transcript. All Wispr text is
made inert first, like Claude's addenda: no embeds, HTML, code or live links. `propagate.safe_addendum` cuts text at 1,500 characters
(`MAX_ADDENDUM`), so it needs a variant without the cap. The file name holds the date and a short id.

*Writing it.* `create_note` joins `decisions.ACTIONS`, with a safety condition: the folder passed the checks above, the file does not
exist, the staged file still has its hash, and the id is not in the ledger. The fetch activity stages each note in
`~/.gardener/imports/`, so workflow history carries ids, paths and hashes, never meeting text. It is written with `rawio.write_atomic`
inside `apply_snapshotted_batch_activity`, so under `vault_lock` with snapshots before and after.

*Imported once.* An `imports(source, source_id, path, ts)` table in `state.db`. A path-keyed decision is not enough:
`DecisionStore.forget_gone` forgets a note that is gone, so one you deleted or moved would come back. `gardener undo` deletes an
imported note that is unchanged, and the ledger keeps it away.

*After the import,* for the new notes: re-index, then `frontmatter`, `tags`, `links` and `propagate`, without waiting for their own
schedules. `propagate` sends the first 4,000 characters of a note to Claude, so the summary comes first. Recommendation: the bulk import
skips `propagate`, so that old meetings do not add outdated decisions to newer notes.

**Phases.** All on one pull request.
1. **Sign-in test, no vault writes.** `gardener wispr login` and `gardener wispr list`. Run `list` again after the access token has
   expired to learn whether unattended use works. A tool outside the allowlist is refused by the client.
2. **`create_note`.** Rule, applier, ledger and undo, fed from a staged file. Refuses an existing file, a private folder and a changed
   staged file; after delete, hand move or undo the note is not created again; undo deletes it.
3. **The workflow and schedule.** Fetch, stage, create; `gardener status` and `doctor` report the last good run and a failed sign-in; a
   fake Wispr in `gardener demo`. Shared and unfinished meetings are skipped; history holds no meeting text; transcripts arrive inert;
   a recorded history is added to `tests/test_replay.py`.
4. **Folder, tags and the follow-on jobs,** with a fake Claude. Nothing outside the lists is applied; a private folder is never chosen.
5. **Bulk import.** Preview, date windows, stop and resume, no duplicates.

[SECURITY.md](../SECURITY.md) (the second secret, and what is sent to Claude), the README and the jobs table in
[reference.md](reference.md) change with them.

**Done when** the bulk import has run once without duplicates, a new meeting arrives in its folder, tagged and linked, within one
schedule interval of its summary being final, a deleted or moved note stays that way, and the schedule has run unattended for a week
without signing in again.

**Risks.** The sign-in stops working and imports stop silently: `gardener status` and `doctor` must report it. Wispr changes its tools.
Transcripts hold other people's words and can be sensitive. A transcript can contain instructions that reach Claude through `propagate`.

**To decide.** How long after a meeting to wait (a few hours is proposed), and whether the bulk import skips `propagate`.
