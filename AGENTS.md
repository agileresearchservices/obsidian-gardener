# Working on Obsidian Gardener (for coding agents and people)

Durable Temporal workflows that keep an Obsidian vault tidy by themselves. A rule in code decides what is applied; every apply is snapshotted and reversible.
Start with [docs/architecture.md](docs/architecture.md), [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

## Set up and check
    python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'     # plus the Temporal CLI for the demo test
    pytest -q
    ruff check gardener tests scripts plugins
    pip install -e plugins/wispr && pytest -q plugins/wispr/tests                 # only if you work on that plugin
    gardener demo                                                                # end to end on a throwaway vault

Work on a branch and open a PR. No status check is required to merge; `scripts/check.sh` runs the checks on this machine
and is worth running before you do. Do not add CI triggers (Actions minutes are limited). Keep it simple: this project favours a small change that a new
user can understand over a clever one.

## Rules that must not be broken
- **Claude is on by default, off only by an explicit no** (`"claude": false` in `config.json`; a missing key means on; a config that cannot be
  read, or holds anything but true or false, counts as off): with it off no note is sent to the Anthropic API. With it on, any note can be.
  Without a credential nothing can be sent either way. Setup asks, defaults to yes, and records the answer.
- **The web is off unless `"web": true`** (asked in setup, default no, and only with Claude on): then the chat may use Anthropic's web search and fetch tools, whose queries
  and addresses leave this computer. Web results are untrusted data like notes (fenced, never an approval; a memory saved after browsing is flagged untrusted).
- **Connector look-ups are off unless `"calendar": true`** (asked in setup, default no, needs Claude on): the chat runs Claude Code headless with only named read-only calendar tools (`gardener/connectors.py`,
  rules in docs/connectors.md); the question is a fixed template plus two dates, never note text; the answer is untrusted data and never an approval.
- **Only what passes the rule is written** (`decisions.skip_reason`): an enabled action at or above its floor. Nobody is asked, so a new action
  needs a floor or a safety condition, and tests for it. The one exception is a change the person directs from the chat (`userwrite.py`:
  create, replace, delete): they see its exact diff and approve it, the approval (a hash of what was shown) is checked again under `vault_lock`,
  and it is never applied by anything else. Chat changes are not proposals: they record nothing in the decision store.
- **An import never makes a second note** for an item already in the vault, wherever it is: checked when listing and again when
  writing (`importing.in_vault`), so it holds after a reinstall with no history.
- **What a user undoes is never redone**, and a change is made once: a hand revert sticks too (addenda: see docs/reference.md).
- **An LLM only proposes.** It never decides what is applied and never applies; its text is made inert before it enters a note.
- **Writes** are atomic and byte-exact, refuse files changed since the proposal, and are snapshotted before and after.
- **Temporal replay:** a change to what a running workflow does must be guarded with `workflow.patched`, or deployed only when nothing is running;
  `tests/test_replay.py` replays recorded histories.
- **One writer:** anything that changes the vault does it while holding `snapshot.vault_lock`.
  New `Proposal` fields need defaults.
- Do not test against a person's real vault, `~/.gardener` or running Temporal server. Tests use temp folders and throwaway servers.

## When planner behaviour changes
`tests/test_golden.py` compares every proposal on the sample vault with a recording. Re-record only for an intended change
(`pytest tests/test_golden.py --update-goldens`) and review the diff.
