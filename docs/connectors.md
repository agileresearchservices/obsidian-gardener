# Connector look-ups (design note, from a spike on 2026-12-21)

Goal: let the chat (and later a morning briefing) look things up in the person's Google Calendar, Slack and email, as a Temporal activity, without Gardener
holding any of those credentials. Calendar (read-only) is built (`gardener/connectors.py`, the chat's `look_up_calendar` tool, setting `"calendar": true`); Slack, email and the briefing are not. This records what a spike proved and the rules any implementation must follow.

## What was tried

Claude Code, run headless (`claude -p`) from a plain process, using the claude.ai connectors the person already signed in to. Calendar first, read-only.

    cd <empty temp folder>
    env -i USER="$USER" HOME="$HOME" PATH=... \
      claude -p "<question>" --model claude-haiku-5-5 \
        --tools ToolSearch \
        --allowedTools ToolSearch mcp__claude_ai_Google_Calendar__list_events \
        --permission-mode dontAsk --permission-prompts none \
        --no-session-persistence --output-format json --max-turns 8 </dev/null

## What was learned

- **It works.** A calendar question was answered from the real calendar in about 3 seconds for roughly $0.001 on Haiku (one to three turns).
- **Connectors are deferred tools:** `--tools ""` (no built-in tools) hides them, because the model needs `ToolSearch` to find them. Allow `ToolSearch` and name the exact `mcp__claude_ai_*` tool
  names in `--allowedTools`.
- **The allow-list holds.** With only the calendar tool allowed, a request to search Gmail was denied (`permission_denials` listed it) and nothing ran. `dontAsk` plus `--permission-prompts none`
  turns every other permission prompt into a denial, so an unattended run cannot wait for, or be talked into, an approval.
- **A scrubbed environment still needs `USER`.** With `env -i` and only `HOME` and `PATH` the connectors were silently missing; adding `USER` (keychain access) fixed it; `TMPDIR` alone did not.
  The model then reports "no Google Calendar tools" instead of failing, so check for that.
- **Ask for what you mean.** The same question returned 2 or 1 events on two runs: the model sometimes counted one calendar and sometimes all of them. Name the calendar, the day and the time zone in the prompt,
  and ask for structured output.
- The calendar connector's tools are read-only (`list_calendars`, `list_events`, `get_event`, `suggest_time`). Gmail's include drafts and labels; Slack's are reads. Allow-list read tools only.

## Rules for an implementation (4b)

1. A `claude_lookup_activity` on the LLM queue, gated by `claude_allowed` and by its own setting (default off, asked in setup in plain words: the question, and what the connector returns, go to Anthropic through Claude Code).
2. The command line above: an empty working directory outside the vault, `--tools ToolSearch`, a fixed list of named read-only tools, `dontAsk`, `--permission-prompts none`, `--no-session-persistence`,
   a scrubbed environment (`PATH`, `HOME`, `USER` only), a timeout, a turn cap. Never `--dangerously-skip-permissions`; never `bypassPermissions`; never the vault as the working directory.
3. The question is built by Gardener from a fixed template plus the person's request: no note text goes in.
4. The answer is untrusted data: it passes through the same fence as a note (`<untrusted>`), is size-capped, and can never by itself start an approval or a write. A memory saved after a look-up is flagged untrusted.
5. Acting on a connector (accepting an invite, sending a message) is a different, later step: an approval card in Gardener and a second, separately allow-listed activity.
6. Employer data (Slack, mail, calendar at work) is the person's decision; the setting states it.

## Not yet checked

- (Checked since: run as a launchd job in the login session, with only PATH, HOME and USER, it read the calendar fine.)
- Slack and Gmail look-ups, rate limits, and how often a connector's sign-in expires ("Needs authentication" in `claude mcp list`).
