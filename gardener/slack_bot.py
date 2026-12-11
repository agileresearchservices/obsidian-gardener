"""Slack Socket Mode listener: Approve/Reject buttons on Gardener's messages send the `decide` signal to the workflow.

    python -m gardener.slack_bot          (needs SLACK_BOT_TOKEN, SLACK_APP_TOKEN, SLACK_ALLOWED_USER; see README)

Security: only SLACK_ALLOWED_USER may decide anything, and a button can only decide proposals that Slack was allowed to
show (never the ones touching `no_llm_folders`). The approval itself is the same Temporal signal the CLI sends."""
from __future__ import annotations
import asyncio, json, logging, os, sys
from temporalio.client import Client
from .decisions import group_label
from .models import DriftConfig
from .settings import drift_config, load_settings
from .slack_notify import build_details_messages, is_hidden, slack_env
from .workflows import Decision, ReorgPlanWorkflow
from pathlib import Path

log = logging.getLogger("gardener.slack_bot")


def authorized(user_id: str, env: dict[str, str]) -> bool:
    allowed = env.get("SLACK_ALLOWED_USER", "")
    return bool(allowed) and user_id == allowed


def parse_value(raw: str) -> tuple[str, str]:
    d = json.loads(raw)
    return d["wf"], d["g"]


async def decide(handle, group: str, approve: bool, cfg: DriftConfig) -> int:
    """Signal approve/reject for every pending, Slack-visible proposal in `group`. Returns how many were decided."""
    pending = await handle.query(ReorgPlanWorkflow.pending)
    ids = [p.id for p in pending if group_label(p) == group and not is_hidden(p, cfg)]
    if ids:
        await handle.signal(ReorgPlanWorkflow.decide, Decision(ids, approve))
    return len(ids)


def resolved_blocks(blocks: list[dict], value: str, text: str) -> list[dict]:
    """Replace the button row that carries `value` with a plain confirmation line."""
    out = []
    for b in blocks:
        if b.get("type") == "actions" and any(e.get("value") == value for e in b.get("elements", [])):
            out.append({"type": "context", "elements": [{"type": "mrkdwn", "text": text}]})
        else:
            out.append(b)
    return out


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
        wf, group = parse_value(action["value"])
        try:
            n = await decide(temporal.get_workflow_handle(wf), group, approve, get_cfg())
            verdict = f"{':white_check_mark: Approved' if approve else ':x: Rejected'} {n} by <@{user}>" if n else "Nothing pending in this group any more"
        except Exception as e:
            log.warning("decision failed: %s", e)
            verdict = f":warning: Could not reach the workflow ({type(e).__name__}); use the CLI"
        msg = body.get("message", {})
        await client.chat_update(channel=body["channel"]["id"], ts=msg["ts"], text=msg.get("text", "Gardener"),
                                 blocks=resolved_blocks(msg.get("blocks", []), action["value"], verdict))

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
        wf, group = parse_value(body["actions"][0]["value"])
        msg, channel = body.get("message", {}), body["channel"]["id"]
        try:
            pending = await temporal.get_workflow_handle(wf).query(ReorgPlanWorkflow.pending)
            ps = [p for p in pending if group_label(p) == group and not is_hidden(p, get_cfg())]
            posts = build_details_messages(group, ps) if ps else [("Nothing pending in this group any more", [])]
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
