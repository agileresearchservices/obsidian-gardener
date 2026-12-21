"""Reminders: "remind me tomorrow at nine to send the report". One `ReminderWorkflow` per reminder (`reminder-<id>`, slow queue): a durable
timer that survives a restart or a closed laptop (when it wakes late it still fires), then one activity that tells the person.

It is started by the chat's tool as a workflow of its own, not as a child of the conversation, so it outlives the conversation's workflow
(which ends after 30 idle minutes). What is stored in Temporal is the reminder's short text, its time and its conversation id; the
notification and the note in the chat do not call Claude. A reminder writes nothing to the vault. At most 20 are waiting at once.

Changing this workflow while reminders wait needs `workflow.patched`."""
from __future__ import annotations
import asyncio, hashlib, subprocess, sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy
from temporalio.exceptions import CancelledError
from temporalio.service import RPCError

with workflow.unsafe.imports_passed_through():
    from . import chat_store
    from .activities import offload
    from .workflows import SLOW_QUEUE

MAX_ACTIVE = 20
MAX_TEXT = 200
MAX_DAYS = 30
QUERY = 'WorkflowType="ReminderWorkflow" AND ExecutionStatus="Running"'


@dataclass
class ReminderInput:
    id: str
    home: str
    convo: str
    text: str
    at: float                 # epoch seconds


def notify(text: str) -> None:
    """A macOS notification (best effort: the chat note is the record). The text is an argument, never part of the script."""
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "Gardener reminder"', "-e", "end run", text[:MAX_TEXT]],
                       capture_output=True, timeout=10, check=False)


@activity.defn
@offload
def reminder_fire_activity(inp: ReminderInput) -> None:
    chat_store.append(inp.home, inp.convo, {"role": "user", "content": f"[Gardener] Reminder: {inp.text}"}, f"reminder:{inp.id}")
    notify(inp.text)


@workflow.defn
class ReminderWorkflow:
    @workflow.run
    async def run(self, inp: ReminderInput) -> str:
        wait = inp.at - workflow.now().timestamp()
        try:
            if wait > 0:
                await workflow.sleep(timedelta(seconds=wait))
        except (asyncio.CancelledError, CancelledError):
            return "cancelled"
        await workflow.execute_activity(reminder_fire_activity, inp, task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=1),
                                        retry_policy=RetryPolicy(maximum_attempts=3))
        return "fired"


# --- the tools' side (an activity's thread; `client` is the worker's) ---

def reminder_id(convo: str, call_id: str) -> str:
    return "reminder-" + hashlib.sha256(f"{convo}:{call_id}".encode()).hexdigest()[:12]


def parse_time(at: str, now: datetime) -> datetime:
    try:
        t = datetime.fromisoformat(at.strip())
    except ValueError:
        raise ValueError('"at" must be a date and time like 2026-12-22T09:00 (local time)') from None
    t = t.astimezone() if t.tzinfo is None else t
    if t <= now:
        raise ValueError("that time has passed")
    if t > now + timedelta(days=MAX_DAYS):
        raise ValueError(f"reminders can be at most {MAX_DAYS} days ahead")
    return t


async def start(client: Client, home: str, convo: str, call_id: str, at: str, text: str) -> str:
    text = " ".join(str(text).split())
    if not text or len(text) > MAX_TEXT:
        raise ValueError(f"the reminder text is 1 to {MAX_TEXT} characters")
    when = parse_time(at, datetime.now().astimezone())
    try:
        active = [w async for w in client.list_workflows(QUERY)]
    except RPCError:                       # a server without visibility (the test server): no cap is checked
        active = []
    rid = reminder_id(convo, call_id)
    if len(active) >= MAX_ACTIVE and not any(w.id == rid for w in active):
        raise ValueError(f"there are already {MAX_ACTIVE} reminders waiting: cancel one first")
    await client.start_workflow(ReminderWorkflow.run, ReminderInput(rid, home, convo, text, when.timestamp()), id=rid, task_queue=SLOW_QUEUE,
                                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING, memo={"text": text, "at": when.isoformat(timespec="minutes"), "convo": convo})
    return f"Reminder {rid} set for {when:%A %d %B %H:%M}: {text}"


async def listing(client: Client, convo: str) -> str:
    out = []
    try:
        async for w in client.list_workflows(QUERY):
            memo = await w.memo()
            if memo.get("convo") == convo:
                out.append(f"{w.id}: {memo.get('at')} {memo.get('text')}")
    except RPCError:
        return "The list of reminders cannot be read right now."
    return "\n".join(out) or "No reminders are waiting."


async def cancel(client: Client, convo: str, rid: str) -> str:
    if not rid.startswith("reminder-"):
        raise ValueError("not a reminder id")
    handle = client.get_workflow_handle(rid)
    memo = await (await handle.describe()).memo()
    if memo.get("convo") != convo:
        raise ValueError("that is not one of this conversation's reminders")
    await handle.cancel()
    return f"Cancelled {rid}."
