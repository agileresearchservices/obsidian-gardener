"""Slack Socket Mode listener: Approve/Reject buttons on Gardener's digest send the `decide` signal to every open approval workflow.

    python -m gardener.slack_bot          (needs SLACK_BOT_TOKEN, SLACK_APP_TOKEN, SLACK_ALLOWED_USER; see README)

Security: only SLACK_ALLOWED_USER may decide anything, and a button can only decide proposals that Slack was allowed to
show (never the ones touching `no_llm_folders`). The approval itself is the same Temporal signal the CLI sends."""
from __future__ import annotations
import asyncio, json, logging, os, sys
from temporalio.client import Client
from . import digest, slack_notify
from .decisions import cli_only, digest_label, key_matches, needs_review_first
from .models import DriftConfig
from .settings import drift_config, load_settings
from .slack_notify import build_details_messages, is_hidden, slack_env
from .workflows import ApprovalWorkflow, Decision
from pathlib import Path
from .paths import HOME

log = logging.getLogger("gardener.slack_bot")


def authorized(user_id: str, env: dict[str, str]) -> bool:
    allowed = env.get("SLACK_ALLOWED_USER", "")
    return bool(allowed) and user_id == allowed


def parse_key(raw: str) -> str:
    """The digest key a button carries ({"k": key}); "" for a message from before the digest existed."""
    return json.loads(raw).get("k", "")


async def decide(temporal, key: str, approve: bool, cfg: DriftConfig, shown: list[str]) -> tuple[list[str], int]:
    """Signal approve/reject for exactly the proposals this digest row displayed (`shown`, recorded when the message was posted)
    that are still pending in some open approval workflow and still Slack-visible. Returns (ids decided, how many currently
    pending proposals match the key but were NOT displayed, and so were left alone)."""
    decided: list[str] = []
    unseen = 0
    allowed = set(shown)
    for wf, pending in (await asyncio.wait_for(digest.pending_by_wf(temporal), 30)).items():
        visible = [p for p in pending if not is_hidden(p, cfg)]
        ids = [p.id for p in visible if p.id in allowed]
        unseen += sum(1 for p in visible if p.id not in allowed and key_matches(key, p, cfg.digest_high_confidence))
        if ids:
            await temporal.get_workflow_handle(wf).signal(ApprovalWorkflow.decide, Decision(ids, approve))
            decided += ids
    return decided, unseen


async def current_digest(temporal, cfg: DriftConfig, exclude: set[str] = frozenset(), note: str = "", opened: frozenset | set = frozenset()):
    """The digest as it is now, with what its buttons will decide. `exclude`: ids just decided (a workflow applies the signal
    a moment later)."""
    pending = [p for ps in (await asyncio.wait_for(digest.pending_by_wf(temporal), 30)).values() for p in ps if p.id not in exclude]
    text, blocks = slack_notify.build_digest_message(pending, cfg, note, opened)
    return text, blocks, slack_notify.digest_shown(pending, cfg)


def build_app(env: dict[str, str], temporal, cfg):
    """`cfg` is a DriftConfig, or a callable returning one (called per click, so config.json edits apply at once)."""
    get_cfg = cfg if callable(cfg) else (lambda: cfg)
    from slack_bolt.async_app import AsyncApp
    app = AsyncApp(token=env["SLACK_BOT_TOKEN"])

    async def handle(ack, body, client, approve: bool):
        await ack()
        user = body["user"]["id"]
        if not authorized(user, env):
            log.warning("ignored button click from unauthorized user %s", user)
            return
        action = body["actions"][0]
        msg, channel = body.get("message", {}), body["channel"]["id"]
        key = parse_key(action["value"])
        try:
            if not key:
                raise LookupError("a message from an older version")
            st = slack_notify.digest_state()
            if st.get("ts") != msg.get("ts"):  # a stale message: its buttons decide nothing (the live digest is the newest one)
                await client.chat_postMessage(channel=channel, thread_ts=msg.get("ts"), text=":information_source: That digest is out of date; use the newest one.")
                return
            if approve and cli_only(key):   # e.g. a button on a digest posted before this rule
                await client.chat_postMessage(channel=channel, thread_ts=msg.get("ts"), text=":mag: Read and approve addenda with `gardener approve list`; Slack does not show their text.")
                return
            if approve and needs_review_first(key) and key not in st.get("opened", []):
                await client.chat_postMessage(channel=channel, thread_ts=msg.get("ts"), text=":mag: Open Details for that row first; Approve appears after you have looked.")
                return
            cfg_now = get_cfg()
            decided, unseen = await decide(temporal, key, approve, cfg_now, st.get("shown", {}).get(key, []))
            verdict = (f"{':white_check_mark: Approved' if approve else ':x: Rejected'} {len(decided)} ({slack_notify.esc(digest_label(key))}) by <@{user}>"
                       if decided else "Nothing pending in that group any more")
            if unseen:
                verdict += f"\n{unseen} similar proposal(s) arrived after this digest and were left for the next one."
            text, blocks, shown = await current_digest(temporal, cfg_now, set(decided), verdict, set(st.get("opened", [])))
            slack_notify.update_digest(msg["ts"], shown=shown)
        except Exception as e:
            log.warning("decision failed: %s", e)
            await client.chat_postMessage(channel=channel, thread_ts=msg.get("ts"), text=f":warning: Could not decide ({type(e).__name__}); use the CLI or wait for the next digest")
            return
        await client.chat_update(channel=channel, ts=msg["ts"], text=text, blocks=blocks)

    @app.action("gardener_approve")
    async def _approve(ack, body, client):
        await handle(ack, body, client, True)

    @app.action("gardener_reject")
    async def _reject(ack, body, client):
        await handle(ack, body, client, False)

    @app.action("gardener_details")
    async def _details(ack, body, client):
        await ack()
        user = body["user"]["id"]
        if not authorized(user, env):
            log.warning("ignored details click from unauthorized user %s", user)
            return
        key = parse_key(body["actions"][0]["value"])
        msg, channel = body.get("message", {}), body["channel"]["id"]
        try:
            cfg_now = get_cfg()
            st = slack_notify.digest_state()
            ids = set(st.get("shown", {}).get(key, [])) if st.get("ts") == msg.get("ts") else set()
            ps = [p for pending in (await asyncio.wait_for(digest.pending_by_wf(temporal), 30)).values() for p in pending
                  if p.id in ids and not is_hidden(p, cfg_now)] if key else []
            posts = build_details_messages(digest_label(key), ps) if ps else [("Nothing pending in this group any more", [])]
            if ps and needs_review_first(key):  # looked at: the row may now show Approve
                st = slack_notify.update_digest(msg["ts"], open_key=key)
                pending_now = [p for pending in (await asyncio.wait_for(digest.pending_by_wf(temporal), 30)).values() for p in pending]
                text, blocks = slack_notify.build_digest_message(pending_now, cfg_now, "", set(st.get("opened", [])))
                slack_notify.update_digest(msg["ts"], shown=slack_notify.digest_shown(pending_now, cfg_now))
                await client.chat_update(channel=channel, ts=msg["ts"], text=text, blocks=blocks)
        except Exception as e:
            log.warning("details failed: %s", e)
            posts = [(f"Could not reach the workflow ({type(e).__name__}); use the CLI", [])]
        for text, blocks in posts:
            await client.chat_postMessage(channel=channel, thread_ts=msg.get("ts"), text=text, **({"blocks": blocks} if blocks else {}))

    return app


async def main() -> int:
    env = slack_env()
    missing = [k for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USER") if not env.get(k)]
    if missing:
        print(f"missing {', '.join(missing)}: put them in ~/.gardener/slack.env (see README)", file=sys.stderr)
        return 1
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
    home = Path(HOME).expanduser()
    cfg = lambda: drift_config(load_settings(home))  # re-read per click: a new never-send folder applies at once
    temporal = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    await AsyncSocketModeHandler(build_app(env, temporal, cfg), env["SLACK_APP_TOKEN"]).start_async()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(main()))
