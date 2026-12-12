# Security and privacy

Gardener edits a folder of your notes, so it is built to be conservative.

**What changes your vault.** Only an approved proposal. Every apply is preceded and followed by a git snapshot (kept outside the vault, in
`~/.gardener/snapshots.git`), and `gardener undo` reverses a batch. Nothing is automatic unless you list actions in `auto_approve`.

**What leaves your machine.**
- By default, nothing. Search runs on a local SQLite index; embeddings come from a local Ollama if you run one.
- If you set `ANTHROPIC_API_KEY`, the jobs that use a model (`links` judging, `propagate`, and the optional rejection reviewer) send titles, tags and
  short excerpts of the notes involved to the Anthropic API.
- If you configure Slack, messages carry note names (and, under Details, their paths), folder and tag names, the frontmatter values proposed,
  section headings, counts and a one-line reason per proposal. When Claude judged a link or drafted an addendum, that reason is written by the model
  and can restate something from a non-private note. Note bodies and addendum text are never posted, and nothing about private folders is: if an
  apply halts, Slack says why without naming files.
- Notes under any folder listed in `no_llm_folders` are never sent to the Anthropic API, never shown in Slack and never proposed for change. List
  your sensitive folders there before enabling a key or Slack.
  Entries are folder paths inside the vault; letter case, Unicode form, stray spaces or slashes and absolute paths do not matter. `init` refuses
  an entry that matches no folder and `doctor` fails on one (a renamed folder is no longer protected until you update the list). Symlinks inside
  the vault are never read or written, because one could show a private note under a public path.

**Data on disk.** `~/.gardener` holds a full-text index of every note (private folders included, since search is local), snapshots of the vault and
the workflow history. Gardener sets the folder to owner-only. The index is built with Ollama on this machine by default; pointing `--ollama-url`
at another machine sends it the text of every note, private ones included.

**Secrets.** Slack tokens live in `~/.gardener/slack.env`, outside the repo. Do not commit them. Only the Slack user you configure can click buttons.

**Dependencies.** Every library has a tested minimum version (CI installs the oldest allowed versions and runs the whole suite), Dependabot proposes
updates weekly, and a weekly `pip-audit` job fails when an advisory is published against anything installed. Supported: Python 3.11 to 3.13 (all in CI).
Tested with Temporal CLI 1.10 (server 1.32); CI installs the latest CLI.

**Reporting a vulnerability.** Open a private security advisory on the GitHub repository (Security tab), or contact the maintainer,
[agileresearchservices](https://github.com/agileresearchservices). Please do not file a public issue for a vulnerability.
