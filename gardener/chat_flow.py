"""One conversation = one workflow (`chat-<uuid>`, on the slow queue). Temporal gives the chat what a plain server loop would not:

- the loop survives a restart: each model call and each tool call is an activity with its own timeout and retry, and the workflow carries on
  from where it was after a worker or laptop restart;
- the person's message and decision are Updates, validated before they are accepted and delivered once (an Update ID is never run twice);
- the people-facing state is a Query, the timeline of what ran is in Temporal's UI, and the writes go to the single writer's queue;
- a long conversation continues as new, carrying only its small state.

What is NOT in Temporal's history: note text. Transcripts and diffs live in files (`chat_store`); activities return ids, counts, paths and
hashes. The model only proposes; a change is written only after `decide` with the digest of the diff the person saw.

Changing what this workflow does while one is running needs `workflow.patched` (tests/test_replay.py replays tests/histories/chat.json)."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass, field, replace
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.contrib.workflow_streams import WorkflowStream, WorkflowStreamState
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from .activities import apply_user_changes_activity, reindex_paths_activity
    from .chat_activities import (DEFAULT_CHAT_MODEL, ApprovalInfo, ChatEvent, chat_note_activity, chat_step_activity, chat_tools_activity,
                                  chat_user_message_activity)
    from .models import DriftConfig
    from .userwrite import approve
    from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE

MAX_MESSAGE = 8000
APPROVAL_HOURS = 24
STEP_RETRY = RetryPolicy(maximum_attempts=3, non_retryable_error_types=["ClaudeNotEnabled"])
IO_RETRY = RetryPolicy(maximum_attempts=3)
WRITE_RETRY = RetryPolicy(maximum_attempts=5)


@dataclass
class Pending:
    info: ApprovalInfo
    created: float                                      # epoch seconds (workflow time)


@dataclass
class ChatInput:
    convo_id: str
    vault_path: str
    home: str
    sqlite_path: str = ""
    ollama_url: str = ""
    embed_model: str = ""
    config: DriftConfig = field(default_factory=DriftConfig)
    model: str = DEFAULT_CHAT_MODEL
    token_budget: int = 400_000                         # input + output tokens over the whole conversation
    max_model_calls: int = 8                            # per message
    max_tool_calls: int = 12                            # per message
    idle_minutes: int = 30
    turns_before_continue: int = 40
    # carried over a Continue-As-New
    pending: list[Pending] = field(default_factory=list)
    tokens_used: int = 0
    turns: int = 0
    batches: int = 0
    timeline: list[str] = field(default_factory=list)
    stream_state: WorkflowStreamState | None = None


def make_input(home: str, convo: str) -> "ChatInput":
    """A conversation's input from config.json, as the page and the morning briefing both start one. A restarted conversation keeps its spent tokens."""
    from pathlib import Path
    from . import chat_store
    from .settings import load_settings
    conf = load_settings(home)
    return ChatInput(convo, str(Path(conf.get("vault", "")).expanduser()), str(home), sqlite_path=str(Path(home) / "index.db"),
                     tokens_used=chat_store.tokens_used(home, convo), ollama_url=conf.get("ollama_url", "http://localhost:11434"),
                     embed_model=conf.get("embed_model", "nomic-embed-text"), **({"model": conf["chat_model"]} if isinstance(conf.get("chat_model"), str) else {}))


@dataclass
class SendMessage:
    text: str


@dataclass
class Decide:
    approval_id: str
    digest: str                                         # of the diff the person was shown
    accept: bool


@dataclass
class ApprovalView:
    id: str
    op: str
    path: str
    digest: str
    created: float


@dataclass
class ChatState:
    status: str                                         # idle | thinking
    queued: int
    pending: list[ApprovalView]
    tokens_used: int
    token_budget: int
    turns: int
    last_error: str
    timeline: list[str]


@workflow.defn
class ChatWorkflow:
    @workflow.init
    def __init__(self, inp: ChatInput) -> None:
        self.stream = WorkflowStream(inp.stream_state)      # the live channel to the page: see chat_activities.ChatEvent
        self.events = self.stream.topic("events", type=ChatEvent)
        self.inp: ChatInput | None = None
        self.queue: list[str] = []
        self.pending: dict[str, Pending] = {}
        self.status, self.last_error = "idle", ""
        self.tokens_used = self.turns = self.batches = 0
        self.timeline: list[str] = []
        self.cancel = False
        self.notes: list[str] = []         # outcomes of decisions made while a turn runs: told to the model between turns, never between a tool request and its result
        self.apply_lock = asyncio.Lock()
        self.seq = 0

    # --- what the person can do ---

    @workflow.update
    async def send_message(self, m: SendMessage) -> int:
        self.queue.append(m.text)
        self.cancel = False
        return self.turns + len(self.queue)

    @send_message.validator
    def _check_message(self, m: SendMessage) -> None:
        if not m.text.strip() or len(m.text) > MAX_MESSAGE:
            raise ApplicationError(f"a message is 1 to {MAX_MESSAGE} characters", non_retryable=True)
        if self.inp and self.tokens_used >= self.inp.token_budget:
            raise ApplicationError("this conversation has used its budget: start a new one", non_retryable=True)
        if len(self.queue) >= 5:
            raise ApplicationError("wait for the answers to your earlier messages", non_retryable=True)

    @workflow.update
    async def decide(self, d: Decide) -> str:
        """Apply (accept) or drop (decline) one staged change. Returns the outcome: applied, already_applied, skipped:<why> or declined."""
        pending = self.pending.pop(d.approval_id)
        info, inp = pending.info, self.inp
        if not d.accept:
            await self._note(f"The person declined the change to {info.path}.")
            self._log(f"declined {info.op} {info.path}")
            self._event("applied", "declined", info.path, info.id)
            return "declined"
        async with self.apply_lock:
            self.batches += 1
            try:
                out = await workflow.execute_activity(
                    apply_user_changes_activity, args=[f"{inp.home}/snapshots.git", inp.vault_path, inp.convo_id, self.batches, [approve(info.change)]],
                    task_queue=WRITE_QUEUE, start_to_close_timeout=timedelta(minutes=5), retry_policy=WRITE_RETRY)
            except ActivityError:
                self.pending[info.id] = pending   # not applied: the person can try again
                raise
            status = out.get(info.path, "skipped:no_result")
            if status in ("applied", "already_applied") and inp.sqlite_path:
                try:
                    await workflow.execute_activity(
                        reindex_paths_activity, args=[inp.vault_path, inp.config, inp.sqlite_path, inp.ollama_url, inp.embed_model, [info.path]],
                        task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=5), retry_policy=IO_RETRY)
                except ActivityError:
                    self._log("the search index could not be updated; the next run will")
        await self._note(f"The person approved the change to {info.path}: {status}.")
        self._log(f"{info.op} {info.path}: {status}")
        self._event("applied", status, info.path, info.id)
        return status

    @decide.validator
    def _check_decide(self, d: Decide) -> None:
        p = self.pending.get(d.approval_id)
        if p is None:
            raise ApplicationError("there is no such change waiting (it may have expired)", non_retryable=True)
        if d.digest != p.info.digest:
            raise ApplicationError("the change is not the one that was shown", non_retryable=True)
        if workflow.now().timestamp() - p.created > APPROVAL_HOURS * 3600:
            raise ApplicationError("this change expired: ask for it again", non_retryable=True)

    @workflow.signal
    def cancel_turn(self) -> None:
        self.cancel = True
        self.queue.clear()

    @workflow.query
    def state(self) -> ChatState:
        inp = self.inp
        return ChatState(self.status, len(self.queue), [ApprovalView(p.info.id, p.info.op, p.info.path, p.info.digest, p.created) for p in self.pending.values()],
                         self.tokens_used, inp.token_budget if inp else 0, self.turns, self.last_error, self.timeline[-60:])

    # --- the loop ---

    def _log(self, text: str) -> None:
        self.timeline.append(text)
        del self.timeline[:-200]

    def _event(self, k: str, t: str = "", path: str = "", id: str = "") -> None:
        self.events.publish(ChatEvent(k, t, path, id))

    async def _note(self, text: str) -> None:
        if self.status == "thinking":
            self.notes.append(text)
            return
        await self._write_note(text)

    async def _write_note(self, text: str) -> None:
        await workflow.execute_activity(chat_note_activity, args=[self.inp.home, self.inp.convo_id, text, self._key("note")], task_queue=SLOW_QUEUE,
                                        start_to_close_timeout=timedelta(minutes=1), retry_policy=IO_RETRY)

    def _key(self, what: str) -> str:
        """Names one transcript entry, so an activity that is retried adds it once."""
        self.seq += 1
        return f"{workflow.info().run_id}:{self.seq}:{what}"

    @workflow.run
    async def run(self, inp: ChatInput) -> str:
        self.inp = inp
        self.pending = {p.info.id: p for p in inp.pending}
        self.tokens_used, self.turns, self.batches, self.timeline = inp.tokens_used, inp.turns, inp.batches, list(inp.timeline)
        carried = 0
        while True:
            try:
                await workflow.wait_condition(lambda: bool(self.queue), timeout=timedelta(minutes=inp.idle_minutes))
            except asyncio.TimeoutError:
                now = workflow.now().timestamp()
                for k in [k for k, p in self.pending.items() if now - p.created > APPROVAL_HOURS * 3600]:
                    del self.pending[k]          # expired
                if self.pending:
                    continue                      # a change is waiting for the person: stay, so it can still be approved
                return "idle"   # the transcript stays on disk; opening the conversation again starts a new workflow over it
            await self._turn(self.queue.pop(0))
            carried += 1
            if carried >= inp.turns_before_continue and not self.queue and workflow.all_handlers_finished():
                await self.stream.continue_as_new(lambda st: [replace(inp, pending=list(self.pending.values()), tokens_used=self.tokens_used, turns=self.turns,
                                                                       batches=self.batches, timeline=self.timeline[-60:], stream_state=st)])

    async def _turn(self, text: str) -> None:
        inp = self.inp
        self.status, self.last_error = "thinking", ""
        self._event("status", "thinking")
        self.turns += 1
        calls = 0
        try:
            await workflow.execute_activity(chat_user_message_activity, args=[inp.home, inp.convo_id, text, self._key("user")], task_queue=SLOW_QUEUE,
                                            start_to_close_timeout=timedelta(minutes=1), retry_policy=IO_RETRY)
            for n in range(inp.max_model_calls):
                if self.cancel:
                    self._log("turn cancelled")
                    break
                step = await workflow.execute_activity(chat_step_activity, args=[inp.home, inp.convo_id, inp.model, self._key("step")], task_queue=LLM_QUEUE,
                                                       start_to_close_timeout=timedelta(minutes=3), retry_policy=STEP_RETRY)
                self.tokens_used += step.tokens
                self._log(f"model call {n + 1}: {step.stop_reason}, {len(step.tool_calls)} tool request(s)")
                if step.stop_reason == "pause_turn":      # Anthropic's own tools (web) ran long: ask again, the transcript carries on from there
                    continue
                if step.stop_reason != "tool_use" or not step.tool_calls:
                    break
                allow = calls + len(step.tool_calls) <= inp.max_tool_calls and self.tokens_used < inp.token_budget
                calls += len(step.tool_calls)
                outcomes = await workflow.execute_activity(chat_tools_activity, args=[inp.home, inp.convo_id, step.tool_calls, allow, self._key("tools")],
                                                           task_queue=SLOW_QUEUE, start_to_close_timeout=timedelta(minutes=3), retry_policy=IO_RETRY)
                for o in outcomes:
                    self._log(f"{o.name}: {'ok' if o.ok else 'refused'}")
                    self._event("tool", o.name)
                    if o.approval:
                        self.pending[o.approval.id] = Pending(o.approval, workflow.now().timestamp())
                        self._event("approval", o.approval.op, o.approval.path, o.approval.id)
        except ActivityError as e:
            cause = e.cause
            self.last_error = getattr(cause, "type", None) or type(cause).__name__
            self._log(f"stopped: {self.last_error}")
        finally:
            self.status = "idle"
            notes, self.notes = self.notes, []
            for n in notes:
                try:
                    await self._write_note(n)
                except ActivityError:
                    pass
            self._event("status", "idle")
