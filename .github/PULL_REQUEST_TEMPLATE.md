## What and why
<!-- One or two sentences: the problem, and the change. -->

## Verification
<!-- What you ran: `pytest -q`, `gardener demo`, a simulation run, a live check. Paste the key result. -->

## Risk
- [ ] Touches privacy (anything sent to an API): added or updated a test that shows nothing is sent without `"claude": true`
- [ ] Changes workflow code: has a `workflow.patched` guard, or is deployed with nothing running; new `Proposal` fields have defaults
- [ ] Changes what is applied or how: has a floor or safety condition, goes through the snapshot path, and is covered by an undo test
- [ ] None of the above
