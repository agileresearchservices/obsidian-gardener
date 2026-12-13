# Roadmap

Where Gardener could go next. None of it is promised or scheduled, and nothing below is built yet.

## 1. Answers from your notes (RAG over the hybrid search)
Retrieve the passages that bear on a question with the existing keyword and meaning search, and give only those to a model to answer from.

- **Passages, not notes.** Search returns one path and a short snippet per note, and the index keeps chunk vectors but not chunk text.
  Store the text with each chunk (existing indexes need one rebuild) and return the best few chunks, at most two or three per note.
- **Every note is retrievable**, so any passage may be sent to the model.
- **Every answer names its sources**, and says so when the notes do not answer the question.
- **Measure retrieval first:** a short list of real questions with the notes that should be found, run without any model.
- The index is only as fresh as the last job run; show its age.

## 2. A Chat tab in the web page
A tab that answers questions with Claude Sonnet (`claude-sonnet-5-5`) from the passages above. Follows item 1.

- Stream the answer, list the notes used (linked to Obsidian), and allow opening the passages that were sent.
- **Off until turned on** in `config.json`. Today nothing on the page leaves your computer; chat changes that, so the page, the README and
  [SECURITY.md](../SECURITY.md) must say what is sent.
- Chat needs POST, and the page accepts only GET today. Keep the `127.0.0.1` and `Host` checks, and add an `Origin` check and a per-page token
  so another web page cannot send questions.
- Treat note text and answers as untrusted: a note can carry instructions (prompt injection). No tools, and render answers as escaped text with
  no images or links the model made up.
- Chat never changes the vault.

## Recommended architecture for chat
Proposals to confirm before any code.

| Concern | Recommendation |
|---|---|
| API | The Messages API with the existing `anthropic` library and sign-in. Not Managed Agents: one retrieval and one call per question needs no hosted loop or sandbox, and history stays on this computer. |
| Where it runs | In the `ui` process, not in Temporal. A turn is interactive and nothing needs resuming, and workflow history would keep copies of note text. This is an exception to "API calls are activities"; record it in [architecture.md](architecture.md). |
| Sessions | A new `~/.gardener/chat.db`, separate from `state.db` and the index: sessions, turns, the paths cited, model and token use. One session per conversation, with a "New chat" button. |
| History sent to the model | Questions and answers of this session, plus passages for the current question only. Cap the turns and tokens and suggest a new chat at the cap; no summarizing at first. |
| Thinking | Start with `effort: "low"` and `thinking: {type: "between_tools"}`, which with no tools means no thinking blocks, so old turns can be trimmed safely. Raise it only if answers are measurably poor. |
| Follow-up questions | "What about the second one?" searches badly. First try searching with the previous question added; add a cheap rewrite call only if that is not enough. |
| Citations | Send passages as documents with the API's citations turned on, so sources come from the API rather than from the model's prose. |
| Memory | None at first beyond the session: the vault is the long-term memory. If preferences should persist later, keep them in one file you can read and edit, written only when you ask. |
| Keeping history | Offer delete for one chat and for all, and expire old chats. |
| Cost | Sonnet costs several cents for a handful of questions. Show tokens per answer and set a daily limit. |

**Order:** retrieval and its test questions; a single-session chat tab; saved sessions; then memory, only if missed.

**To decide:** how long chats are kept, the daily limit, and whether the model may later run more searches itself (a tool loop: better answers
to broad questions, at more cost and complexity).

## 3. Notes from Wispr Flow
A scheduled Temporal job that watches Wispr Flow for new meetings and scratchpad notes and brings them into the vault, tagged and filed.

**Getting the data.** Wispr Flow already transcribes, so Gardener fetches transcripts and summaries rather than transcribing audio itself.
- Recommended: Wispr Flow's hosted MCP server (`https://api.wisprflow.ai/connect/mcp`), signed in with OAuth and read-only. The worker would be
  its own MCP client and keep its own token. **Try this first:** that the sign-in keeps working unattended is not verified.
- Not recommended: reading the desktop app's local database. It is undocumented and may change with any update.
- We found no public REST API for meeting notes (third-party sources only; check Wispr's documentation).

**The job** (`GardenerImport`, for example every 30 minutes):
1. List items changed since the last saved position. Skip meetings still running or without a finished summary.
2. Fetch each new one and write one note to an inbox folder: frontmatter with the Wispr id, date and attendees, then the summary, then the
   transcript. Text is made inert first, as model-written text is today.
3. Leave tagging and filing to the existing `tags` and `reorg` jobs, so imported notes follow the same rules as any other. They arrive over time,
   not all at once: cap the notes per run, including the first backfill.

**Rules to settle in the design**
- Creating notes is a new action: it needs a safety condition, tests, a snapshot and `gardener undo`, and writes under the vault lock.
- Each Wispr id is imported once. A note you delete, move or undo is not brought back.
- A note you have edited is never overwritten when Wispr changes it later.
- Import only your own meetings by default; shared ones are other people's notes.
- Activities pass ids, not transcript text, so workflow history holds no copies.
- Open: keep full transcripts in the vault or only summaries with a link; the inbox folder's name; how far back the first run goes.
