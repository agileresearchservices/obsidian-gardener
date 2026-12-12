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

## Directions to think about
Larger changes, not decided or designed. Each needs its own design before any code.

### Drop Slack
Fewer moving parts and a much shorter setup (no app, tokens or channel). Until there is a web page, approving would be terminal only, so
the two are best considered together. If Slack goes, the Slack setup item above goes with it.

### Choose your AI provider
Anthropic, OpenAI, Gemini or a local model through Ollama, for both the language model and embeddings.
- Anthropic has no embeddings API, so embeddings would come from one of the others (or a service such as Voyage AI).
- Judging uses Anthropic's Message Batches today; a provider interface has to work without them.
- Changing the embedding model means rebuilding the search index, and cached verdicts must be keyed by provider and model.
- Private folders must stay out of every remote provider, and the README must say plainly what each choice sends where.

### Hosted version with a web page
Run Gardener on a server (GCP is one example) with a web page for searching the vault and for watching and controlling the gardening:
review proposals, approve, undo, see runs and schedules. It would replace Slack.
- The vault would live on the server, so it needs a way to stay in step with the vault you edit (and to handle conflicts).
- This changes the privacy promise: notes leave your machine. Private folders need a decision (never upload them, or encrypt them).
- A page that can read notes and change the vault needs real sign-in, HTTPS and an audit trail.
- Temporal could be self-hosted on the same server or be Temporal Cloud.

### Backups to cloud storage
Scheduled, encrypted backups of the vault, the snapshot history and Temporal's data to object storage (GCS, S3 or similar), with a
tested restore. Useful for a local install too.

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
