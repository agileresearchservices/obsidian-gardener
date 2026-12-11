# Security and privacy

Gardener edits a folder of your notes, so it is built to be conservative.

**What changes your vault.** Only an approved proposal. Every apply is preceded and followed by a git snapshot (kept outside the vault, in
`~/.gardener/snapshots.git`), and `gardener undo` reverses a batch. Nothing is automatic unless you list actions in `auto_approve`.

**What leaves your machine.**
- By default, nothing. Search runs on a local SQLite index; embeddings come from a local Ollama if you run one.
- If you set `ANTHROPIC_API_KEY`, the jobs that use a model (`links` judging, `propagate`, and the optional rejection reviewer) send titles, tags and
  short excerpts of the notes involved to the Anthropic API.
- If you configure Slack, messages carry note titles, tag names and counts. Note content is never posted.
- Notes under any folder listed in `no_llm_folders` are never sent to the Anthropic API, never shown in Slack and never proposed for change. List
  your sensitive folders there before enabling a key or Slack.

**Secrets.** Slack tokens live in `~/.gardener/slack.env`, outside the repo. Do not commit them. Only the Slack user you configure can click buttons.

**Reporting a vulnerability.** Open a private security advisory on the GitHub repository (Security tab), or email the maintainer listed on the
GitHub profile. Please do not file a public issue for a vulnerability.
