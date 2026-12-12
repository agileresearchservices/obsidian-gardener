# Roadmap

Where Gardener could go next. None of it is promised or scheduled; the current state is meant to be good enough to use.

## Before the first release (0.1.0)
- Install from a clean clone on a second machine, following only the README.
- Tag `v0.1.0` and date it in the [changelog](../CHANGELOG.md). This is the first run of the release workflow, so check its draft.
- When the repository becomes public, turn on private vulnerability reporting and secret scanning.

## Easier setup for Claude and Slack (worth doing before inviting others)
- Background services do not receive `ANTHROPIC_API_KEY`: today they only work with an `ant auth login` profile. Read the key from a
  private file in `~/.gardener`, as the Slack tokens are, and say in the README how to provide it.
- Ship a Slack app manifest file and a short step-by-step, and let a command set the channel instead of editing `config.json`.
- List the prerequisites (Python, pipx, the Temporal CLI, with Linux links) before the first command.

## Ideas for later
- A short recording of `gardener demo` for the README.
- A "prepare release" workflow that opens the version-bump pull request, and publishing to PyPI.
- Background services on Linux (`gardener service` is macOS only; `gardener up` works on both).
- Python 3.14, once the dependencies support it.
- Make `gardener undo` also reverse changes made just before a worker crash when another batch ran before the retry
  (see [known behaviours](reference.md#known-behaviours)).

## Not planned
- Windows.
- Auto-approving model-written addenda.
- Letting a model decide an approval or apply a change.
