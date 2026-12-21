"""Look-ups in the person's own accounts through Claude Code and the claude.ai connectors they already signed in to (calendar first).
Rules and the spike that settled them: docs/connectors.md.

Gardener holds no credential. It runs `claude -p` as a child process with only the named read-only tools allowed, every other permission
prompt denied, no built-in tools, an empty working folder outside the vault, a scrubbed environment, a timeout and a turn cap. The question
is built here from a fixed template and two dates: no note text goes in. What comes back is untrusted data for the caller to fence."""
from __future__ import annotations
import os, shutil, subprocess, tempfile
from datetime import date, datetime
from pathlib import Path

MAX_DAYS = 14
TIMEOUT = 120
MAX_CHARS = 8000
CALENDAR_TOOLS = ("mcp__claude_ai_Google_Calendar__list_calendars", "mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Google_Calendar__get_event")
MODEL = "claude-haiku-5-5"


class LookupError(Exception):
    pass


def claude_path() -> str | None:
    return shutil.which("claude") or (str(Path.home() / ".local/bin/claude") if (Path.home() / ".local/bin/claude").exists() else None)


def _day(text: str) -> date:
    try:
        return date.fromisoformat(str(text).strip())
    except ValueError:
        raise LookupError("dates are like 2026-12-22") from None


def calendar_prompt(start: str, end: str) -> str:
    a, b = _day(start), _day(end)
    if b < a:
        raise LookupError("the end is before the start")
    if (b - a).days >= MAX_DAYS:
        raise LookupError(f"at most {MAX_DAYS} days at a time")
    tz = datetime.now().astimezone().tzname()
    return (f"Using only the Google Calendar tools, list my events from {a.isoformat()} through {b.isoformat()} (inclusive), across all my calendars, "
            f"in my local time zone ({tz}). One line per event: date, start-end time, title, and location if it has one. Oldest first. "
            "If there are none, say there are none. Do not add anything else.")


def command(prompt: str) -> list[str]:
    exe = claude_path()
    if not exe:
        raise LookupError("Claude Code (`claude`) is not installed on this computer")
    return [exe, "-p", prompt, "--model", MODEL, "--tools", "ToolSearch", "--allowedTools", "ToolSearch", *CALENDAR_TOOLS,
            "--permission-mode", "dontAsk", "--permission-prompts", "none", "--no-session-persistence", "--output-format", "text", "--max-turns", "8"]


def environment() -> dict[str, str]:
    """Nothing of this process's environment but what Claude Code needs to find its sign-in (USER matters: without it the connectors vanish)."""
    home = str(Path.home())
    return {"PATH": f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "HOME": home, "USER": os.environ.get("USER", "")}


def run(cmd: list[str]) -> str:
    with tempfile.TemporaryDirectory(prefix="gardener-lookup-") as empty:      # an empty folder, never the vault
        try:
            p = subprocess.run(cmd, cwd=empty, env=environment(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            raise LookupError("the calendar look-up took too long") from None
    out = p.stdout.strip()
    if p.returncode != 0 or not out:
        raise LookupError("the calendar look-up failed (is Claude Code signed in, with the Google Calendar connector on?)")
    if "calendar tools" in out.lower() and ("not available" in out.lower() or "no google calendar" in out.lower() or "none are available" in out.lower()):
        raise LookupError("Claude Code could not reach the Google Calendar connector (sign in again in Claude Code)")
    return out[:MAX_CHARS]


def calendar(start: str, end: str) -> str:
    return run(command(calendar_prompt(start, end)))

