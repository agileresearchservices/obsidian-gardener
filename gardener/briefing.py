"""The morning briefing: on a Temporal Schedule (weekday mornings, created PAUSED: `gardener schedule enable briefing` turns it on), Gardener opens a
new chat conversation and asks it for a short briefing, so the day starts with one to read (Chat page, newest conversation) and a notification.

It is the chat doing the work with its own tools (search and read the vault, `Memory/` notes, the calendar if that is on), with the same limits and
the same rule: it can only propose changes, and nothing is written without an approval. The prompt below is fixed; no note text goes into it.
It never speaks aloud by itself. It uses Claude (a few cents a day), so it does nothing when Claude is off.

Changing this workflow while it runs needs `workflow.patched`."""
from __future__ import annotations
import asyncio, subprocess, sys, uuid
from dataclasses import dataclass
from datetime import timedelta
from temporalio import activity, workflow
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy

with workflow.unsafe.imports_passed_through():
    from .settings import claude_allowed
    from .workflows import SLOW_QUEUE

SCHEDULE = "gardener-briefing"
PROMPT = ("Good morning. Give me a short briefing for today, under 200 words. "
          "1) What changed in my vault in the last day or two (new or edited notes) and anything in them that looks like an open loop: a to-do, an unanswered question, a pending decision. "
          "2) Anything in my Memory notes that matters today. "
          "3) If you can read my calendar, my events today and tomorrow. "
          "Name the notes you used by path and say plainly what you could not check. Do not propose any change to my notes.")
_NS = uuid.UUID("5d0a7c1e-9a1b-4c52-8b0e-7c1c3f6f2a10")


@dataclass
class BriefingInput:
    home: str


def notify(text: str) -> None:
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "Gardener"', "-e", "end run", text],
                       capture_output=True, timeout=10, check=False)


@activity.defn
async def briefing_activity(inp: BriefingInput) -> str:
    """Start a conversation, ask for the briefing, wait for the answer, and say it is ready. Returns the conversation id ("" when Claude is off).
    Safe to retry: the conversation id and the Update id come from this run's id."""
    from .chat_flow import ChatWorkflow, SendMessage, make_input
    if not claude_allowed(inp.home):
        return ""
    client = activity.client()
    run_id = activity.info().workflow_run_id
    convo = f"chat-{uuid.uuid5(_NS, run_id)}"
    await client.start_workflow(ChatWorkflow.run, make_input(inp.home, convo), id=convo, task_queue=SLOW_QUEUE,
                                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING)
    handle = client.get_workflow_handle(convo)
    await handle.execute_update(ChatWorkflow.send_message, SendMessage(PROMPT), id=f"briefing-{convo}")
    for _ in range(150):                          # up to about five minutes
        activity.heartbeat()
        await asyncio.sleep(2)
        state = await handle.query(ChatWorkflow.state)
        if state.status == "idle" and not state.queued:
            break
    await asyncio.to_thread(notify, "Your morning briefing is ready: open the Chat page.")
    return convo


@workflow.defn
class BriefingWorkflow:
    @workflow.run
    async def run(self, inp: BriefingInput) -> str:
        return await workflow.execute_activity(briefing_activity, inp, task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=8),
                                               heartbeat_timeout=timedelta(minutes=2), retry_policy=RetryPolicy(maximum_attempts=2))
