# Roadmap

Where Gardener could go next. None of it is built, promised or scheduled. Each item has a goal, its scope, a design, phases that
could each be one small pull request, how to tell it works, risks, and the decisions the owner still has to make.

**Recommendation** marks a choice proposed here, to confirm before any code. **Unverified** marks something nobody has checked yet.
Statements about the current code were checked against `main` on 2026-12-13; Claude API facts against Anthropic's documentation, and
Wispr Flow facts against Wispr's own repository and docs, on the same day.

## Order and dependencies

| Item | Needs | Changes the vault | Sends data out |
|---|---|---|---|
| 1. Answers from your notes (retrieval) | nothing | no | no (it only selects text) |
| 2. Chat tab | 1 | no | yes: question, passages and history to Anthropic |
| 3. Wispr Flow import | nothing | yes: a new `create_note` action | no new sending, but imported notes join the Claude jobs' input |
| 4. Lift the private-folder restriction | nothing | yes: private notes become changeable | yes: private notes become sendable |

**Suggested order (Recommendation):** 1a → 1b → 1c → 2a → 2b → 2c, with 3a (the Wispr sign-in test) early, since it has the most
unknowns, then 3b → 3c → 3d. Item 4 whenever the owner decides. If 4 lands first, items 1 to 3 drop their private-folder steps; if it
lands later, building those steps on `privacy.is_private` means item 4 removes them in one place.

**Until item 4 is built, the private-folder rule applies to everything here:** notes under `no_llm_folders` are never sent to the
Anthropic API and never changed, by chat and by imports too. The other rules in [AGENTS.md](../AGENTS.md) hold as well: only what passes
the rule is written, under `snapshot.vault_lock`, snapshotted; an LLM only proposes; a change to what running workflows do is guarded
with `workflow.patched` or deployed when nothing is running; tests use temp folders and fakes, never a real vault, `~/.gardener`,
Wispr account or running server.

## 1. Answers from your notes (retrieval over the hybrid search)

**Goal.** Given a question, find the few passages in the vault that bear on it, using the existing keyword and meaning search, so that a
model (item 2) can answer from those passages and nothing else.

**Scope:** passage text in the index, a `passages()` function, a way to see exactly what would be sent, and a retrieval test.
**Non-goals:** calling a model (item 2), a new search engine or embedding model, re-ranking with a model.

**Today (checked).** `query.search()` fuses two lists by reciprocal-rank fusion (`RRF_K = 60`): `keyword_hits` (FTS5 BM25 over whole
notes, with a snippet) and `semantic_hits` (nearest chunks in sqlite-vec, collapsed to one path per note, no text). With `redact=True`
and a `DriftConfig` it drops hits for which `privacy.is_private` is true, after fusion, titles included. The `chunks` table holds only
`(id, path)`: chunk text comes from `sqlite_index.chunk_text()` (paragraphs packed to `CHUNK_CHARS` = 800, title in front), is embedded
and then discarded. The index covers every note, private folders and `archive/` included. It is refreshed only when a job runs.

**Design.**
1. **Split long paragraphs, keep the chunk text, rebuild once.** `chunk_text()` packs paragraphs up to about `CHUNK_CHARS` but never splits
   one, and only a blank line ends a paragraph, so a long list, table or transcript becomes one oversized chunk. Its vector blurs several
   topics, and past the embedding model's limit (2,048 tokens reported for `nomic-embed-text`) the end may be dropped (**Unverified**).
   On 2026-12-13 the owner's index had 766 chunks: median 694 characters, 15% over 1,000, 19 over 2,000, the largest 7,259. Split an
   oversized paragraph at line, then sentence, then word boundaries. Add a `text` column to `chunks` in `SqliteIndex._init_schema`, and
   rebuild existing indexes by re-embedding every note: the chunks change, so their text cannot be backfilled from the old ones.
   `index_notes` also writes `meta('indexed_at')`. Changed vectors can move link scores, so compare link proposals before and after.
2. **`query.passages(index, question, cfg, embed=None, notes=6, per_note=2) -> list[Passage]`**, where a `Passage` is path, title,
   text and score. It calls `search(..., redact=True, cfg=cfg)`; `cfg` has no default, so no caller can forget the filter. For each
   note kept it ranks the note's chunks by distance to the question's vector when the index has vectors (sqlite-vec's
   `vec_distance_cosine`, **Unverified** in the pinned 0.1.9), otherwise by how many of the question's terms (`query._terms`) they
   contain, and keeps the best `per_note`. A total cap (about 6,000 characters, Recommendation) bounds what a request costs.
3. **Privacy:** private notes are dropped by path before any of their text is read. A public note can still name or quote a private
   one; filtering is by folder, not by content.
4. **See what would be sent:** `gardener query --passages "question"` prints the passages and the index age, always redacted.

**Phases.**
- **1a. Better chunks, stored.** Tests: no chunk exceeds the size limit, even from one paragraph with no line breaks, and no text is lost
  in splitting; a new index stores the text; an old one is rebuilt; `indexed_at` changes only when something was indexed.
- **1b. `passages()` and `query --passages`.** Tests: a private note is never returned even when it is the best match (path, title and
  text all absent); at most `per_note` passages per note; keyword-only works without vectors; nothing found returns an empty list.
- **1c. Retrieval test.** A short list of questions over the demo's sample vault (`demo.build_sample`), each with the notes that must be
  found, checked without Ollama or any model. The owner can keep a personal list for the real vault outside the repository.

**Done when** the retrieval test passes, `query --passages` shows the text a model would get, and no test can make a private note appear.

**Risks.** Splitting a long paragraph can separate a thought from its context. Keyword matches are per note, so in a long note the best chunk is chosen by
term counts, which can miss. The index can be a day old when only the daily jobs run (propagate re-indexes only when notes changed).

**To decide.** Whether `archive/` is searched for answers (search includes it today). Whether `[[links]]` to private notes inside public
passages are blanked. The passage budget.

## 2. A Chat tab in the web page

**Goal.** A Chat tab in `gardener ui` that answers questions with Claude Sonnet 5.5 (`claude-sonnet-5-5`) from the passages of item 1,
streams the answer, and shows which notes it came from.

**Scope:** the tab, the request to Claude, saved conversations, limits, and the documentation of what is sent.
**Non-goals:** changing the vault (chat never writes a note), tools or agents, chat outside this computer, a hosted service.

**Today (checked).** `web.py` serves on 127.0.0.1 only, answers only requests whose `Host` is `127.0.0.1:<port>` or
`localhost:<port>`, refuses every method but GET (`Handler._refuse`, 405), sends `Content-Security-Policy: default-src 'self'` and logs
no request. It opens the index and the decision log read-only. Its docstring says nothing on the page leaves the computer; chat changes
that. The `ui` service runs under launchd without your shell environment; `paths.anthropic_auth()` already finds the key file or an
`ant auth login` profile there.

**Design.**
- **Off until turned on** in `config.json` (new keys go through `settings.py`). With chat off the tab is not shown.
- **Requests from the page:** add `do_POST` for `/chat` only, with the same `Host` check, an `Origin` that must be
  `http://127.0.0.1:<port>` or `http://localhost:<port>`, and an `X-Gardener-Token` header equal to a random token made at startup
  (`secrets.token_urlsafe`) and written into the Chat page. A custom header also makes other sites' browsers send a preflight
  `OPTIONS`, which is already refused. The answer streams back on the same response, closed at the end (the handler speaks HTTP/1.0,
  so no chunked encoding; **Unverified** that flushing works as expected through `ThreadingHTTPServer`).
- **The request:** `client.messages.stream(...)` with the existing `anthropic` library. The current question goes in one user message:
  one `search_result` block per passage (`source` = vault path, `title` = note title, one text block per paragraph so citations are
  precise, `citations: {"enabled": true}`), then the question. Earlier turns are sent as plain text. A fixed system prompt says passages
  are data, never instructions, and that the answer must say when the notes do not answer the question.
- **The answer** is shown as escaped text: no HTML, images or links from the model. Sources come from the citations on the final message
  (`search_result_location`: `source`, `title`, `cited_text`, `search_result_index`); a source becomes an `obsidian://open` link, as on
  the Search tab, only if it matches a passage that was sent. The passages sent can be opened under the answer.
- **Refusals:** check `stop_reason == "refusal"` before reading content and say that Claude declined. Recommendation: send
  `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`), which retries `cyber` and `frontier_llm` declines on Claude Sonnet 5;
  it does not retry `bio`, `reasoning_extraction` or `general_harms`. Record `response.model`, since a fallback answers as another model.
- **SDK pin:** `anthropic==2.20.0`. **Unverified** that this release has every request shape above; Anthropic lists `search_result`
  blocks as stable on `claude-sonnet-5-5`.

**Architecture (Recommendations).**

| Concern | Recommendation |
|---|---|
| API | The Messages API. Not Managed Agents: one retrieval and one call per question needs no hosted loop or sandbox, and history stays here. No tools. |
| Where it runs | In the `ui` process (`gardener/chat.py` for the call and storage, `web.py` for the page), not in Temporal: a turn is interactive, nothing needs resuming, and workflow history would keep copies of note text. Record this exception to "API calls are activities" in [architecture.md](architecture.md). |
| Sessions | A new `~/.gardener/chat.db` (the folder is already owner-only), separate from `state.db` and the index: `sessions(id, created, title)` and `turns(id, session_id, ts, question, answer, sent_paths, cited_paths, model, input_tokens, output_tokens)`. A "New chat" button and a list of past chats. |
| History sent | The last few turns (6, say) as question and answer text only, plus passages for the current question only. At the cap, suggest a new chat. No summarizing. |
| Thinking and effort | `output_config: {"effort": "low"}` and `thinking: {"type": "between_tools"}`. On Sonnet 5.5, `{"type": "disabled"}` is rejected; `between_tools` is the lowest setting (no extended thinking), is accepted only at effort `high` or below, takes no other field in `thinking`, and allows no per-message effort change. Only answer text is stored and resent, never thinking blocks, so rebuilding the history each turn cannot trip the API's check on edited history. If answers are measurably poor, try adaptive thinking at `low` or `medium`. |
| Follow-up questions | "What about the second one?" searches badly. First search with the previous question added; add a cheap rewrite call only if a measured case needs it. |
| Citations | `search_result` blocks with citations, which Anthropic provides for RAG. Not `output_config.format`: citations with structured output is a 400. |
| Streaming | Show text deltas as they arrive; citations also stream (`citations_delta`), but building the source list from the final message is simpler. |
| Message Threads, compaction, caching | None at first. Threads (beta) keep a conversation on Anthropic's side for minutes, are append-only and fix most request fields, while this history changes each turn and requests stay small; they are also not eligible for zero data retention. Compaction (beta) is for conversations near the context limit, which the turn cap prevents. A short system prompt may be below the minimum size that caches; check `usage.cache_read_input_tokens` once there is usage. |
| Memory | None at first beyond the session: the vault is the long-term memory. If preferences should persist later: a `Chat Notes.md` at the vault root that the owner writes and Gardener only reads, as with `Folder Rules.md`, added to `system_notes` and sent with each question. The model never writes it. |
| Privacy over time | Read `config.json` before every request and leave out history turns whose sent or cited notes are private *now*. Delete one chat or all; expire old chats. |
| Cost | Sonnet 5.5 costs $2 per million input tokens and $10 per million output tokens. About 6,000 tokens in and 800 out is roughly 2 cents a question (estimate). Show tokens per answer and stop at a daily token limit. |

**Phases.**
- **2a. The tab and its guard, without Claude.** A fake model echoes the passages. Tests: POST without the token, with another `Origin`
  or another `Host` gets 403; other methods still get 405; GET pages are unchanged; the tab is hidden when chat is off; the vault is
  untouched.
- **2b. One question, one answer, with Claude.** Passages, streaming, sources, refusals, tokens shown. In the same PR,
  [SECURITY.md](../SECURITY.md) ("What leaves your machine"), the README and the `web.py` docstring say what chat sends. Tests with a
  fake client that records the request: no private path, title or text in it; `search_result` blocks as described; an answer containing
  `<img src=x>` or a Markdown link renders as text; only sources that were sent become links.
- **2c. Saved conversations.** `chat.db`, history, the turn cap, delete, expiry and the daily limit. Tests: a turn whose note became
  private is not resent; the limit refuses the next question; delete removes the rows.
- **2d. Memory note**, only if missed.

**Done when** a question on the demo vault streams an answer with linked sources, the fake-client test proves nothing private is sent, the
documents say what leaves the machine, and turning chat off removes the tab.

**Risks.** A note can carry instructions (prompt injection); with no tools and escaped output the harm is a wrong or misleading answer,
which the sources let you check. Questions and answers are stored in `chat.db`. Cost grows with use; the daily limit bounds it.

**To decide.** The config key and that it defaults to off; how long chats are kept; the daily limit; the turn cap; whether to send
`fallbacks`; and whether the model may later run more searches itself (a tool loop: better answers to broad questions, at more cost and
complexity).

## 3. Notes from Wispr Flow

**Goal.** A scheduled Temporal job that watches Wispr Flow for new meeting notes (and, if wanted, scratchpad notes), writes each one into
the vault once, and leaves tagging and filing to the existing jobs, so notes arrive and settle over time without anyone running anything.

**Transcription.** Wispr Flow's Notetaker already transcribes meetings; Gardener fetches the transcript and summary and does not process
audio. Wispr's developer API ([api-docs.wisprflow.ai](https://api-docs.wisprflow.ai/introduction)) converts audio that you send into
text, with its own key and billing; it is not needed here (non-goal), and dictation history was not among the tools listed below.

**Scope:** sign-in, a read-only client, the import job, a `create_note` action, and how imported notes get tagged and filed.
**Non-goals:** writing anything back to Wispr, updating a note after import, importing audio.

**What we know about getting the data (checked 2026-12-13).**
- Wispr's official repository [Wispr-AI/wispr-flow-plugin](https://github.com/Wispr-AI/wispr-flow-plugin) names the server
  `https://api.wisprflow.ai/connect/mcp`: a remote MCP server, signed in with your Wispr Flow account (OAuth), no API key. It needs
  Notetaker with Cloud Sync on for meetings and transcripts; enterprise admins must enable it; HIPAA-covered accounts cannot use it.
- That README says access is read-only. The Wispr Flow connector offered in Claude today also lists tools that write (`add_to_meeting_notes`,
  `edit_meeting_notes`, `create_folder`, `rename_folder`, `add_meeting_to_folder`, `edit_memory` and more). So assume the server can
  write, and let Gardener call only an allowlist: `search_meetings`, `get_meeting`, `search_scratchpad_notes`, `get_scratchpad_note`.
- From those tools' descriptions: `search_meetings` pages newest-modified first; its `since`/`until` filter by when a meeting started, not
  when it changed; results include meetings shared with you (`shared=true`, with an `owner`) and a `has_transcript` flag; paging stops at
  1,000 results. `get_meeting` returns the summary whole and notes and transcript in ranges of at most 40,000 characters, with an offset
  to continue. `search_scratchpad_notes` filters by modification time.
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
  modified time. Scratchpad notes, if included: modified since the last run and then unchanged for a day.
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
- **Tagging and filing by the existing jobs (checked):** `tags` proposes only for notes with fewer than `tag_min_tags` (2) tags, only
  tags the vault already uses, applied at 0.85 or more. `reorg` needs `Folder Rules.md`, looks only at the vault root and top-level
  inbox folders (`inbox_folders`), and applies a move at 0.9 or more with 3 units of evidence from 2 kinds; a tag counts as evidence
  only when its first part names an allowed folder. A transcript starts with no links and no tags, so expect many imported notes to
  stay in the inbox. If the watcher service runs, a new loose note triggers `reorg` after 2 minutes, before `tags` has run.
- **Claude jobs:** an imported note is a new note, so `propagate` sends its first 4,000 characters to Claude and may add addenda to
  older notes it affects, and `links` may judge it. That can be useful (decisions made in a meeting reach older notes) and it sends
  meeting text to Anthropic.

**Phases.**
- **3a. Sign-in test, no vault writes.** `gardener wispr login` and `gardener wispr list` (ids, titles, dates of your own meetings). Run
  `list` again after the access token has expired to learn whether unattended use works. Tests with a fake MCP server: a tool outside
  the allowlist is refused by the client.
- **3b. The `create_note` action, without Wispr.** Rule, applier, ledger and undo, fed from a staged file. Tests: refuses an existing
  target, a private target and a changed staged file; after delete, hand move or undo the note is not created again; undo deletes it;
  snapshots are taken; the golden test is unchanged (no planner changes).
- **3c. The import job.** Fetch, stage, propose; the `gardener-import` schedule; a step in `gardener demo` with a fake Wispr. Tests:
  shared and unfinished meetings are skipped; the per-run cap holds; the recorded workflow history contains no transcript text; embeds,
  HTML and URLs in a transcript arrive inert; a recorded history added to `tests/test_replay.py`.
- **3d. Measure filing.** On the demo vault, how many imported notes get tags and moves. If too few move: a map that you write, from
  Wispr folder to vault folder, used as the note's first location (a rule in code, Recommendation only if measured as needed).
- With 3c: [SECURITY.md](../SECURITY.md) (the second secret; transcripts enter the vault and the Claude jobs' input like any note), the
  README and the jobs table in [reference.md](reference.md).

**Done when** a new meeting appears in the inbox folder within one schedule interval of its summary being final, appears once, stays
deleted or moved when you do that, can be undone, and the job has run unattended for a week without signing in again.

**Risks.** The sign-in stops working and imports stop silently: `gardener status` and `doctor` must report it. Wispr changes its tools.
Transcripts hold other people's words and can be sensitive. A transcript can contain instructions that reach Claude through `propagate`.

**To decide.** The import folder's name (it must be an inbox folder and must not be private, or nothing can be created there); full
transcripts in the vault or only summaries with the Wispr link; scratchpad notes yes or no; how far back the first run goes; shared
meetings (default: no); whether `propagate` treats imported notes as sources; how long after a meeting to wait.

## 4. Lift the private-folder restriction

**Goal.** The owner wants Claude and the jobs to work on the whole vault. Today notes under `no_llm_folders` are never sent to the
Anthropic API and never changed; this item removes that across the app. Until it is built, the restriction applies everywhere, items 1
to 3 included.

**What it means.** From the first run after deploying, notes in former private folders can be changed automatically (tags, frontmatter,
links, moves, addenda) and their text sent to Anthropic: titles, tags and 700-character excerpts for link judging, up to 4,000 characters
of a changed note and passages of older notes for `propagate`, and passages for chat. What has been sent cannot be taken back. The
moves and edits are snapshotted and can be undone like any other.

**Today, without code (checked).** Emptying `no_llm_folders` in `config.json` already gives this for one vault: every run reads the file
when it starts, and with an empty list nothing is private.

**Shape (to decide).** (a) Remove the feature: code, options and documents. (b) Keep it, defaulting to nothing private, which is the
config change above made the default.

**What (a) touches (checked):** `privacy.py` (`is_private`, `sendable_links`, `is_hidden`); the planners (`planner.plan_reorg`,
`planner.plan_links`, `tagging.plan_tags`, `frontmatter.py`, and the link-judging and propagation call sites in `activities.py`); `workflows.py` (the "private
folder" skip, and `ApplyInput.private`, which must keep its default because recorded histories carry it); `applier.apply_move` and
`public` (`skipped:linked_from_private`); `undo.py`; `query --redact`; `init --private`; `preflight.check_private` and `doctor`;
`settings.load_settings`; the install message in `schedule.py`; the `private` label in `decisions.summary`; the `web.py` docstring; the
demo's private-folder checks; `tests/test_private_folders.py`; [SECURITY.md](../SECURITY.md), [architecture.md](architecture.md),
[reference.md](reference.md), the README, `.claude/skills/gardener/SKILL.md` and the rule in `AGENTS.md`.

**Kept, because it protects the vault for other reasons:** symlinks are not followed (`paths_guard.safe_path`), writes cannot leave the
vault, `## Never move` folders stay, and the index stays local unless `--ollama-url` points elsewhere.

**Phases.** One pull request: code, tests and documents must agree, and most of it is deletion. Deploy only when nothing is running
(pause the schedules, wait, restart the worker, unpause), because it changes what running workflows decide. `doctor` says that a leftover
`no_llm_folders` no longer does anything.

**Done when** a note in a formerly private folder is planned, applied and may be sent in the demo, the documents no longer promise the
restriction, and the replay test passes.

**To decide.** (a) or (b), and whether it lands before or after items 1 to 3. This project may become public, and other users may rely on
the restriction.
