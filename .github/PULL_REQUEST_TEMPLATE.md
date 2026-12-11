## What and why
<!-- One or two sentences: the problem, and the change. -->

## Verification
<!-- What you ran: `pytest -q`, `gardener demo`, a simulation run, a live check. Paste the key result. -->

## Risk
- [ ] Touches privacy (`no_llm_folders`, Slack output, anything sent to an API): added or updated a test that shows private notes stay out
- [ ] Changes workflow code: has a `workflow.patched` guard if an approval can be open across a deploy; new `Proposal` fields have defaults
- [ ] Writes to a vault: goes through the approval + snapshot path, and is covered by an undo test
- [ ] None of the above
