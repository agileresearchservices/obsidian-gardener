# Security and privacy

Gardener edits a folder of your notes, so it is built to be conservative.

**What changes your vault.** Gardener changes notes without asking. A rule in code (`gardener/decisions.py`) decides: an enabled action, at or above
its confidence floor, passing its safety condition, touching no private folder. A model never applies anything or decides what passes: it proposes (link choices and addendum text), and a rule in code decides. Every apply is preceded and
followed by a git snapshot (kept outside the vault, in `~/.gardener/snapshots.git`), `gardener undo` reverses a batch, and what you undo is not done
again. `--preview`, or `"automation": "off"` in `config.json`, writes nothing.

**Model-written text enters your notes unread.** `propagate` writes a sentence or two composed by Claude into older notes. A model reads note text,
so a note can contain instructions that try to steer what it writes (prompt injection), and the result can simply be wrong. Before it is written the
text is made inert: it cannot leave its callout, and embeds, HTML, code and live links or URLs are disabled; it is dated, marked as an update and
names its source note. To turn it off, leave `add_addendum` out of `actions`, or disable the `propagate` schedule. `schedule install` enables the
Claude jobs when a Claude credential works, so list your private folders first, or use `--paused`.

**What leaves your machine.**
- By default, nothing. Search runs on a local SQLite index; embeddings come from a local Ollama if you run one.
- With a Claude sign-in (`ant auth login`) or an Anthropic API key, the jobs that use a model (`links` judging and `propagate`) send titles, tags and excerpts of the notes involved to the
  Anthropic API.
- Notes under any folder listed in `no_llm_folders` are never sent to the Anthropic API and never changed. List your sensitive folders there before
  signing in or adding a key.
  Entries are folder paths inside the vault; letter case, Unicode form, stray spaces or slashes and absolute paths do not matter. `init` refuses
  an entry that matches no folder and `doctor` fails on one (a renamed folder is no longer protected until you update the list). Symlinks inside
  the vault are never read or written, because one could show a private note under a public path.

**Plugins.** A plugin is extra code you install; it runs with your permissions, so install only what you trust. The Wispr Flow plugin
reads your own meetings through Wispr's MCP server, calling only its two read tools. To file each meeting, its title, date,
attendee names and summary are sent to the Anthropic API with your folder names and tags; afterwards it is a note like any other,
so `links` and `propagate` may send excerpts of it. Its sign-in is a second secret, `~/.gardener/wispr_token.json`, readable by you
alone. Meeting text is staged under `~/.gardener/imports` only while a run is in progress, and does not enter Temporal's history
(meeting titles do, in file paths).

**Data on disk.** `~/.gardener` holds a full-text index of every note (private folders included, since search is local), snapshots of the vault and
the workflow history. Gardener sets the folder to owner-only. The index is built with Ollama on this machine by default; pointing `--ollama-url`
at another machine sends it the text of every note, private ones included.

**Secrets.** Gardener's own only secret is your Anthropic credential: `ANTHROPIC_API_KEY`, an `ant auth login` profile, or a key you put in
`~/.gardener/anthropic_api_key`. Gardener only reads it and never writes or logs it. Keep that file readable by you alone, and do not commit it.

**Dependencies.** Every library, including the ones those depend on, is pinned to an exact version, Dependabot proposes updates monthly, and a monthly `pip-audit` job fails when an
advisory is published against anything installed. Supported: Python 3.11 and newer; pull requests are tested on the author's machine.
Tested with Temporal CLI 1.10 (server 1.32); the manual CI run installs the latest CLI.

**Reporting a vulnerability.** Open a private security advisory on the GitHub repository (Security tab), or contact the maintainer,
[agileresearchservices](https://github.com/agileresearchservices). Please do not file a public issue for a vulnerability.
