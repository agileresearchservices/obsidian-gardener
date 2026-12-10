"""Slack messages for Gardener: what is waiting for approval, and how an apply went.

Disclosure rule (decided with the user): titles, the action and a short one-line reason only. Never addendum text or
note content, and nothing about notes in `no_llm_folders`; those proposals are summarised as a count and can only be
decided in the CLI. Tokens come from the environment or ~/.gardener/slack.env (never from chat or the repo)."""
from __future__ import annotations
import json, logging, os
from pathlib import Path
from .decisions import group_label
from .models import DriftConfig, Proposal
from .privacy import is_private

log = logging.getLogger(__name__)
ENV_FILE = "~/.gardener/slack.env"
MAX_GROUPS, MAX_LINES, MAX_REASON = 8, 5, 140


def slack_env(path: str = ENV_FILE) -> dict[str, str]:
    """os.environ plus KEY=VALUE lines from ~/.gardener/slack.env (environment wins)."""
    out: dict[str, str] = {}
    f = Path(path).expanduser()
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    return {**out, **{k: v for k, v in os.environ.items() if k.startswith("SLACK_")}}


def involved_paths(p: Proposal) -> list[str]:
    """Vault paths a proposal touches, to decide whether Slack may mention it."""
    paths = [p.target]
    if p.action == "add_addendum" and "<-" in p.id:
        paths.append(p.id.split("<-", 1)[1].rsplit(":", 1)[0])
    if p.action == "add_link" and p.payload.get("link_path"):
        paths.append(p.payload["link_path"])
    if p.action == "move" and p.payload.get("to"):
        paths.append(p.payload["to"])
    return paths


def is_hidden(p: Proposal, cfg: DriftConfig) -> bool:
    return any(is_private(x, cfg) for x in involved_paths(p))


def split_visible(proposals: list[Proposal], cfg: DriftConfig) -> tuple[list[Proposal], int]:
    vis = [p for p in proposals if not is_hidden(p, cfg)]
    return vis, len(proposals) - len(vis)


def _title(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".md")


def _short(s: str) -> str:
    s = " ".join(s.split())
    return s if len(s) <= MAX_REASON else s[:MAX_REASON - 1] + "…"


def build_proposals_message(wf_id: str, proposals: list[Proposal], cfg: DriftConfig) -> tuple[str, list[dict]]:
    vis, hidden = split_visible(proposals, cfg)
    groups: dict[str, list[Proposal]] = {}
    for p in vis:
        groups.setdefault(group_label(p), []).append(p)
    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    text = f"Gardener: {len(proposals)} proposal{'s' * (len(proposals) != 1)} waiting for review"
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": text[:150]}},
                          {"type": "context", "elements": [{"type": "mrkdwn", "text": f"workflow `{wf_id}`"}]}]
    for label, ps in ordered[:MAX_GROUPS]:
        lines = [f"• *{_title(p.target)}*: {_short(p.reason)}" for p in ps[:MAX_LINES]]
        if len(ps) > MAX_LINES:
            lines.append(f"…and {len(ps) - MAX_LINES} more")
        body = f"*{label}* ({len(ps)})\n" + "\n".join(lines)
        value = json.dumps({"wf": wf_id, "g": label})[:1900]
        blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": body[:2900]}},
                   {"type": "actions", "elements": [
                       {"type": "button", "text": {"type": "plain_text", "text": f"Approve all {len(ps)}"}, "style": "primary",
                        "action_id": "gardener_approve", "value": value},
                       {"type": "button", "text": {"type": "plain_text", "text": "Reject all"}, "style": "danger",
                        "action_id": "gardener_reject", "value": value}]}]
    notes = []
    if len(ordered) > MAX_GROUPS:
        notes.append(f"{len(ordered) - MAX_GROUPS} more group(s): `python -m gardener.approve list {wf_id}`")
    if hidden:
        notes.append(f"{hidden} proposal(s) touch private folders and are not shown here; decide them in the CLI")
    if notes:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(notes)}]})
    return text, blocks


def build_result_message(wf_id: str, results: dict[str, str], halted: str) -> tuple[str, list[dict]]:
    counts: dict[str, int] = {}
    for s in results.values():
        k = "applied" if s == "applied" else "already applied" if s == "already_applied" else "skipped"
        counts[k] = counts.get(k, 0) + 1
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing to apply"
    if halted:
        text = f"Gardener HALTED: {halted}"
        body = f":warning: *Apply halted* ({summary}).\n{halted}\nNothing further was applied; the snapshot before the batch is in the snapshots repo."
    else:
        text = f"Gardener applied changes: {summary}"
        body = f":white_check_mark: *Apply finished*: {summary}."
    return text, [{"type": "section", "text": {"type": "mrkdwn", "text": body[:2900]}},
                  {"type": "context", "elements": [{"type": "mrkdwn", "text": f"workflow `{wf_id}`"}]}]


def resolve_channel(client, channel: str) -> str:
    """A member id (U...) means a DM: open it. Anything else is used as a channel id."""
    if channel.startswith("U"):
        return client.conversations_open(users=[channel])["channel"]["id"]
    return channel


def make_client(env: dict[str, str] | None = None):
    from slack_sdk import WebClient
    env = env if env is not None else slack_env()
    return WebClient(token=env["SLACK_BOT_TOKEN"])
