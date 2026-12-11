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
MAX_GROUPS, MAX_REASON, TEXT_BUDGET = 8, 140, 2800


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


def _group_body(ps: list[Proposal], budget: int = TEXT_BUDGET) -> str:
    """Every title in the group, as many as fit Slack's text limit. A group whose proposals all share one reason
    shows that reason once and lists the titles compactly; otherwise one line per proposal."""
    reasons = {_short(p.reason) for p in ps}
    if len(reasons) == 1 and len(ps) > 1:
        head, parts = f"_{next(iter(reasons))}_\n", [_title(p.target) for p in ps]
        sep, fmt = ", ", lambda x: x
    else:
        head, parts = "", [f"• *{_title(p.target)}*: {_short(p.reason)}" for p in ps]
        sep, fmt = "\n", lambda x: x
    out, used = [], len(head)
    for i, part in enumerate(parts):
        if used + len(part) + len(sep) > budget - 40:
            return head + sep.join(out) + f"{sep}…and {len(parts) - i} more (`python -m gardener.approve list <workflow-id> --full`)"
        out.append(fmt(part)); used += len(part) + len(sep)
    return head + sep.join(out)


def detail_line(p: Proposal) -> str:
    """Everything about one proposal that is safe to show in Slack: path, action, reason, and the exact metadata change.
    Never addendum text or note content."""
    pl = p.payload or {}
    bits = [f"`{p.target}`", f"_{p.action}_"]
    if p.action == "set_frontmatter":
        bits.append("set " + ", ".join(f"{k}={v}" for k, v in (pl.get("set") or {}).items()))
    elif p.action == "add_tag":
        bits.append(f"tag #{pl.get('tag', '?')}" + (" (new)" if pl.get("new") else ""))
    elif p.action == "rename_tag":
        bits.append(f"rename tag #{pl.get('old', '?')} -> #{pl.get('new', '?')}")
    elif p.action == "write_taxonomy":
        bits.append("create the tag taxonomy note")
    elif p.action == "add_link":
        bits.append(f"link to [[{pl.get('link', '')}]]")
    elif p.action == "add_addendum":
        bits.append(f"addendum from {pl.get('source', '?')}" + (f", section '{pl['section']}'" if pl.get("section") else "")
                    + (f", impact {pl['impact']}" if pl.get("impact") else "") + " (text not shown in Slack)")
    return "• " + " | ".join(bits) + f"\n   {_short(p.reason)}"


def build_details_messages(label: str, ps: list[Proposal], chunk: int = 600, per_message: int = 40) -> list[tuple[str, list[dict]]]:
    """The full list for one group. Slack collapses any text block over ~700 characters behind "Show more", so the list is
    split into short blocks (each fully visible) and into as many thread replies as needed (Slack allows 50 blocks each)."""
    texts, cur = [], f"*{label}* ({len(ps)} proposals)\n"
    for p in ps:
        line = detail_line(p)[:500]
        if len(cur) + len(line) + 1 > chunk:
            texts.append(cur); cur = ""
        cur += line + "\n"
    texts.append(cur)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": t}} for t in texts]
    return [(f"Details: {label}", blocks[i:i + per_message]) for i in range(0, len(blocks), per_message)]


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
        body = f"*{label}* ({len(ps)})\n" + _group_body(ps)
        value = json.dumps({"wf": wf_id, "g": label})[:1900]
        blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": body[:2900]}},
                   {"type": "actions", "elements": [
                       {"type": "button", "text": {"type": "plain_text", "text": f"Approve all {len(ps)}"}, "style": "primary",
                        "action_id": "gardener_approve", "value": value},
                       {"type": "button", "text": {"type": "plain_text", "text": "Reject all"}, "style": "danger",
                        "action_id": "gardener_reject", "value": value},
                       {"type": "button", "text": {"type": "plain_text", "text": "Details"},
                        "action_id": "gardener_details", "value": value}]}]
    notes = []
    if len(ordered) > MAX_GROUPS:
        notes.append(f"{len(ordered) - MAX_GROUPS} more group(s): `python -m gardener.approve list {wf_id}`")
    if hidden:
        notes.append(f"{hidden} proposal(s) touch private folders: not shown here, rejected automatically (never sent to Slack)")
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


def build_warning_message(wf_id: str, text: str) -> tuple[str, list[dict]]:
    """A short operational warning. Callers pass counts only, never note names or content."""
    return f"Gardener warning: {text}", [{"type": "section", "text": {"type": "mrkdwn", "text": f":warning: {text}"[:2900]}},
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
