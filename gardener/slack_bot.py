"""Slack Socket Mode listener: Approve/Reject buttons on Gardener's digest send the `decide` signal to every open approval workflow.

    python -m gardener.slack_bot          (needs SLACK_BOT_TOKEN, SLACK_APP_TOKEN, SLACK_ALLOWED_USER; see README)

Security: only SLACK_ALLOWED_USER may decide anything, and a button can only decide proposals that Slack was allowed to
show (never the ones touching `no_llm_folders`). The approval itself is the same Temporal signal the CLI sends."""
from __future__ import annotations
import asyncio, json, logging, os, sys
from temporalio.client import Client
from . import digest, slack_notify
from .decisions import digest_label, key_matches
from .models import DriftConfig
from .settings import drift_config, load_settings
from .slack_notify import build_details_messages, is_hidden, slack_env
from .workflows import ApprovalWorkflow, Decision
from pathlib import Path

log = logging.getLogger("gardener.slack_bot")


def authorized(user_id: str, env: dict[str, str]) -> bool:
    allowed = env.get("SLACK_ALLOWED_USER", "")
    return bool(allowed) and user_id == allowed


def parse_key(raw: str) -> str:
    """The digest key a button carries ({"k": key}); "" for a message from before the digest existed."""
    return json.loads(raw).get("k", "")


async def decide(temporal, key: str, approve: bool, cfg: DriftConfig) -> list[str]:
    """Signal approve/reject for every pending, Slack-visible proposal matching `key` in EVERY open approval workflow.
    Returns the proposal ids decided."""
    decided: list[str] = []
    for wf, pending in (await digest.pending_by_wf(temporal)).items():
        ids = [p.id for p in pending if not is_hidden(p, cfg) and key_matches(key, p, cfg.digest_high_confidence)]
        if ids:
            await temporal.get_workflow_handle(wf).signal(ApprovalWorkflow.decide, Decision(ids, approve))
            decided += ids
    return decided


async def current_digest(temporal, cfg: DriftConfig, exclude: set[str] = frozenset(), note: str = ""):
    """The digest as it is now. `exclude`: ids just decided (a workflow applies the signal a moment later)."""
    pending = [p for ps in (await digest.pending_by_wf(temporal)).values() for p in ps if p.id not in exclude]
    return slack_notify.build_digest_message(pending, cfg, note)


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
            cfg_now = get_cfg()
            decided = await decide(temporal, key, approve, cfg_now)
            verdict = (f"{':white_check_mark: Approved' if approve else ':x: Rejected'} {len(decided)} ({digest_label(key)}) by <@{user}>"
                       if decided else "Nothing pending in that group any more")
            text, blocks = await current_digest(temporal, cfg_now, set(decided), verdict)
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
            ps = [p for pending in (await digest.pending_by_wf(temporal)).values() for p in pending
                  if not is_hidden(p, cfg_now) and key_matches(key, p, cfg_now.digest_high_confidence)] if key else []
            posts = build_details_messages(digest_label(key), ps) if ps else [("Nothing pending in this group any more", [])]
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
    home = Path("~/.gardener").expanduser()
    cfg = lambda: drift_config(load_settings(home))  # re-read per click: a new never-send folder applies at once
    temporal = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    await AsyncSocketModeHandler(build_app(env, temporal, cfg), env["SLACK_APP_TOKEN"]).start_async()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(main()))
