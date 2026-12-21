# Security and privacy

Gardener edits a folder of your notes, so it is built to be conservative.

**What changes your vault.** Gardener changes notes without asking. A rule in code (`gardener/decisions.py`) decides: an enabled action, at or above
its confidence floor and passing its safety condition. A model never applies anything or decides what passes: it proposes (link choices and addendum text), and a rule in code decides. Every apply is preceded and
followed by a git snapshot (kept outside the vault, in `~/.gardener/snapshots.git`), `gardener undo` reverses a batch, and what you undo is not done
again. `--preview`, or `"automation": "off"` in `config.json`, writes nothing. The one change that no rule decides is one you direct from the chat: you see the exact diff, your approval is a hash of what you saw and is checked again at write time against the file as it is then (a note edited since, or a proposal altered after you saw it, is refused), a delete moves the note to `.trash/`, and it is snapshotted like any batch. Anything that can reach the chat server could ask for a change, but none is written without that approval.

**Model-written text enters your notes unread.** `propagate` writes a sentence or two composed by Claude into older notes. A model reads note text,
so a note can contain instructions that try to steer what it writes (prompt injection), and the result can simply be wrong. Before it is written the
text is made inert: it cannot leave its callout, and embeds, HTML, code and live links or URLs are disabled; it is dated, marked as an update and
names its source note. To turn it off, leave `add_addendum` out of `actions`, or disable the `propagate` schedule. `schedule install` enables the
Claude jobs only when Claude is turned on and the credential works; `--paused` enables none.

**What leaves your machine.**
- Search runs on a local SQLite index with embeddings from Ollama on this computer; it sends nothing.
- Claude is on unless you say no. `gardener setup` asks (Enter means yes) and records the answer in `config.json`; a missing key means on, and
  a config that cannot be read counts as off. It only works once you have signed in or given an API key. To turn it off, answer no in setup
  or set `"claude": false`.
- **Web research is a separate yes.** Only with `"web": true` (setup asks; the default is no, and it needs Claude on) can the chat search the web and read pages, using Anthropic's
  own search and fetch tools (Gardener fetches nothing itself). What it searches for and the page addresses leave this computer; the model is told never to put note text or private names in them,
  and the Chat page lists everything sent to the web, but that is a request to a model, not a guarantee. Pages it reads are untrusted data and can never approve a change.
- **Calendar look-ups are a separate yes.** Only with `"calendar": true` (setup asks; default no; needs Claude on) can the chat read your Google Calendar, by running Claude Code with the Google Calendar connector you signed in to there. Gardener holds no calendar credential; the command allows only named read-only calendar tools, denies every other permission, runs in an empty folder with a minimal environment, and its question is a fixed template with two dates (no note text). The dates and your events pass through Anthropic; events are treated as untrusted data and cannot approve a change.
- **With Claude on, any note can be sent to the Anthropic API.** `links` and `propagate` send titles, tags and excerpts of the notes
  involved, and imported meetings are filed with it. There are no private folders: no setting keeps a folder, or a single note, out.
  `## Never move` in `Folder Rules.md` only stops filing. The only control is turning Claude on or off (`gardener setup`). If a note must
  never be sent, turn Claude off or keep the note outside the vault.
- Symlinks inside the vault are never read or written.
- `gardener upgrade` and `gardener doctor` read the version tags of the project's GitHub repository (`git ls-remote`), sending
  nothing about you or your vault. `GARDENER_NO_UPDATE_CHECK=1` stops `doctor` doing it.

**Memory.** `Memory/` notes (the chat agent's long-term memory, once it exists) are persistent, searched and trusted by later conversations, so a bad one would keep misleading the agent. They are ordinary notes you can read and delete; their text is made inert (no links, tags, embeds or code); one proposed after the agent read text you did not write is marked `provenance: untrusted` and says so at the top; and the jobs never edit them.

**Plugins.** A plugin is extra code you install; it runs with your permissions, so install only what you trust. Set-up installs
plugins from the same commit as Gardener itself. The `ui` plugin serves one page on 127.0.0.1 only: every part of it only reads, except Chat, whose changes need your approval of their exact diff. The `mcp` plugin is a stdio server for your own Claude clients: it returns
any note the agent asks for (search results and full text), so with it registered, any note can be sent to the Anthropic API by that agent. It
refuses everything when `"claude": false`, reorders its search results with a small Claude model (the query and the best 20 matching passages are sent to it; it returns scores only, and any failure keeps the search order), never writes, and never reads outside the index or through a symlink. The Wispr Flow plugin
reads your own meetings through Wispr's MCP server, calling only its two read tools. With Claude on, each meeting's title, date,
attendee names and summary are sent to the Anthropic API with your folder names and tags to file it; afterwards it is a note like
any other, so `links` and `propagate` may send excerpts of it. Its sign-in is a second secret, `~/.gardener/wispr_token.json`, readable by you
alone. Meeting text is staged under `~/.gardener/imports` only while a run is in progress, and does not enter Temporal's history
(meeting titles do, in file paths).

**Data on disk.** `~/.gardener` holds a full-text index of every note, snapshots of the vault and the workflow history. Gardener sets the
folder to owner-only. The index is built with Ollama on this machine by default; pointing `--ollama-url` at another machine sends it the
text of every note.

**Temporal.** Gardener runs its own Temporal server on 127.0.0.1 only (ports 7234 and 8234), with the UI's newsfeed turned off.

**No login on this computer.** Neither Temporal nor the `ui` page asks who is calling. Any program or user account on this
computer that can reach those ports can read your notes (the page and the job history) and start jobs that change the vault.
Do not run Gardener on a computer you share with people you would not show the vault to. The Chat part of the page (127.0.0.1:8765) can start a change, so
its API checks more than the other pages: every request, whatever its method, must carry this computer's Host header; API calls need a token that only the page it
serves holds; writes need the page's own Origin and a JSON body; replies never use inline script and model text is only ever put on the page as text.
A program running as you can still read the page and so the token: what it could then do is ask for a change, which is written only after the
person approves its exact diff on this page, and which `gardener undo` reverses.

The optional `speech` add-on is a local service on 127.0.0.1:8767 that turns reply text into audio with Kokoro on this computer: it answers only this computer's Host header, keeps nothing, and only the Gardener page's server calls it (through the same token and Origin checks as the rest of the chat API). Its model files are fetched once from the kokoro-onnx GitHub release and checked against fixed SHA-256 hashes.

Voice in the chat is off until you turn it on. Talk uses your browser's speech recognition and only fills the text box (you press Send): in Chrome the audio goes
to Google, in Safari it can stay on this computer; Gardener never receives audio. Speak replies reads the model's reply text, with the `speech` add-on's Kokoro voice if it is running and otherwise the browser's voices on this computer. Approvals, notes
and tool output are never spoken, and nothing is approved by voice.

Reminders set in the chat are Temporal workflows of their own (up to 20 waiting, 30 days ahead): Temporal keeps their short text, time and conversation id, they write nothing to the vault, and when one is due Gardener shows a macOS notification and leaves a note in the chat; neither calls Claude. `gardener stop` does not cancel them; ask the chat to cancel one, or cancel it in the Temporal UI.

The morning briefing (a paused-by-default weekday schedule) starts a chat conversation with a fixed prompt, so it reads notes, Memory and, if on, the calendar, with every limit and rule of the chat: it only proposes, never writes, and costs a few cents a day on Claude; it does nothing when Claude is off.

The chat also spends money and keeps text. Each conversation has a token budget (400,000, kept in the transcript so waiting does not reset it), a turn is
limited in model and tool calls, and `gardener stop` cancels running chat turns. Transcripts (`~/.gardener/chat/<id>.jsonl`) and the proposals beside them
(`<id>.proposals/`, with full diffs, so a deleted note's whole text) are plain files readable only by you and are kept until you delete them; delete a
conversation's files to forget it. They hold note text the model read, so treat that folder like the vault. If Claude is turned off, a running conversation
stops sending at its next model call.

**Uninstalling.** `gardener uninstall` deletes Gardener's saved secrets (the API key file and the Wispr token); they are not backed up.
A backup in `~/gardener-backups` (readable by you alone) holds note snapshots and history, so treat it like the vault. It does not sign
you out of `ant` or change environment variables.

**Secrets.** Gardener's own only secret is your Anthropic credential: `ANTHROPIC_API_KEY`, an `ant auth login` profile, or a key you put in
`~/.gardener/anthropic_api_key`. Gardener only reads it and never writes or logs it. Keep that file readable by you alone, and do not commit it.

**Dependencies.** Every library, including the ones those depend on, is pinned to an exact version, Dependabot proposes updates monthly, and a monthly `pip-audit` job fails when an
advisory is published against anything installed. Supported: Python 3.11 and newer; pull requests are tested on the author's machine.
Tested with Temporal CLI 1.10 (server 1.32).

**Reporting a vulnerability.** Open a private security advisory on the GitHub repository (Security tab), or contact the maintainer,
[agileresearchservices](https://github.com/agileresearchservices). Please do not file a public issue for a vulnerability.
