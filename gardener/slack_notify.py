"""Slack messages for Gardener: what is waiting for approval, and how an apply went.

Disclosure rule (decided with the user): titles, the action and a short one-line reason only. Never addendum text or
note content, and nothing about notes in `no_llm_folders`; those proposals are summarised as a count and can only be
decided in the CLI. Tokens come from the environment or ~/.gardener/slack.env (never from chat or the repo)."""
from __future__ import annotations
import json, logging, os
from collections import Counter
from pathlib import Path
from .decisions import HIGH_BUTTON_KINDS, KIND_ORDER, digest_key, digest_label, group_label
from .models import DriftConfig, Proposal
from .privacy import is_private

log = logging.getLogger(__name__)
ENV_FILE = "~/.gardener/slack.env"
DIGEST_FILE = "~/.gardener/digest.json"  # where the live digest message is (channel id + ts), so a newer one can supersede it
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


def _button(text: str, action_id: str, key: str, style: str = "") -> dict:
    b = {"type": "button", "text": {"type": "plain_text", "text": text[:75]}, "action_id": action_id, "value": json.dumps({"k": key})[:1900]}
    return {**b, "style": style} if style else b


def build_digest_message(pending: list[Proposal], cfg: DriftConfig, note: str = "") -> tuple[str, list[dict]]:
    """ONE message for everything waiting, from every open approval workflow. Proposals are grouped by kind (all links
    together, not one row per note) and split by confidence, so the usual decision is one click per kind, or one click for
    everything high-confidence. Moves, addenda and the like keep one row per group. Buttons carry only a key
    (decisions.digest_key); the bot applies it to every open approval workflow."""
    vis, hidden = split_visible(pending, cfg)
    high = cfg.digest_high_confidence
    groups: dict[str, list[Proposal]] = {}
    for p in vis:
        groups.setdefault(digest_key(p, high), []).append(p)

    def rank(k: str):
        if k.startswith("g:"):
            return (1, 0, 0, -len(groups[k]), k)
        kind, tier = k.split(":")
        return (0, KIND_ORDER.index(kind), tier != "high", 0, k)

    ordered = sorted(groups, key=rank)
    text = f"Gardener: {len(pending)} proposal{'s' * (len(pending) != 1)} waiting for review" if pending else "Gardener: nothing waiting for review"
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": text[:150]}}]
    if note:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note[:2900]}]})
    bulk_high = [k for k in ordered if not k.startswith("g:") and k.endswith(":high") and k.split(":")[0] in HIGH_BUTTON_KINDS]
    n_high = sum(len(groups[k]) for k in bulk_high)
    if len(bulk_high) >= 2:
        blocks.append({"type": "actions", "elements": [_button(f"Approve all high-confidence ({n_high})", "gardener_approve", "all:high", "primary")]})
    for k in ordered[:MAX_GROUPS]:
        ps = groups[k]
        notes_n = len({p.target for p in ps})
        label = digest_label(k)
        head = f"*{label}* ({len(ps)}" + (f" across {notes_n} notes)" if k[:2] != "g:" and notes_n < len(ps) else ")")
        blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": (head + "\n" + _group_body(ps))[:2900]}},
                   {"type": "actions", "elements": [_button(f"Approve {len(ps)}", "gardener_approve", k, "primary"),
                                                     _button("Reject", "gardener_reject", k, "danger"),
                                                     _button("Details", "gardener_details", k)]}]
    notes = []
    if len(ordered) > MAX_GROUPS:
        notes.append(f"{len(ordered) - MAX_GROUPS} more group(s): `python -m gardener.approve list <workflow-id>`")
    if hidden:
        notes.append(f"{hidden} proposal(s) touch private folders: not shown here, rejected automatically (never sent to Slack)")
    if notes:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "\n".join(notes)}]})
    return text, blocks


KIND_BY_PREFIX = {"fm": "frontmatter", "tag": "tags", "rename": "tag renames", "link": "links", "move": "moves",
                  "addendum": "addenda", "taxonomy": "taxonomy note"}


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
        kinds = Counter(KIND_BY_PREFIX[k.split(":", 1)[0]] for k, v in results.items() if v == "applied" and k.split(":", 1)[0] in KIND_BY_PREFIX)
        what = f" ({', '.join(f'{n} {k}' for k, n in sorted(kinds.items()))})" if kinds else ""
        body = f":white_check_mark: *Apply finished*: {summary}{what}."
    return text, [{"type": "section", "text": {"type": "mrkdwn", "text": body[:2900]}},
                  {"type": "context", "elements": [{"type": "mrkdwn", "text": f"workflow `{wf_id}`"}]}]


def build_warning_message(wf_id: str, text: str, style: str = "warning") -> tuple[str, list[dict]]:
    """A short operational message (style "warning", or "info" for routine notes such as auto-rejections). Callers pass counts
    only, never note names or content."""
    icon, label = (":warning:", "warning") if style == "warning" else (":broom:", "note")
    return f"Gardener {label}: {text}", [{"type": "section", "text": {"type": "mrkdwn", "text": f"{icon} {text}"[:2900]}},
                                         {"type": "context", "elements": [{"type": "mrkdwn", "text": f"workflow `{wf_id}`"}]}]


def remember_digest(client, channel_id: str, ts: str, path: str = "") -> None:
    """Record where the live digest is and turn the previous one into a one-line "superseded" note, so only the newest
    message has buttons. Best effort: a failure here never matters to the caller."""
    f = Path(path or DIGEST_FILE).expanduser()
    try:
        prev = json.loads(f.read_text())
    except (OSError, ValueError):
        prev = None
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"channel": channel_id, "ts": ts}))
    except OSError as e:
        log.warning("could not record the digest message (%s)", e)
    if prev and prev.get("ts") and prev["ts"] != ts:
        try:
            client.chat_update(channel=prev["channel"], ts=prev["ts"], text="Gardener digest (superseded)",
                               blocks=[{"type": "context", "elements": [{"type": "mrkdwn", "text": "_Superseded by a newer digest below._"}]}])
        except Exception as e:  # noqa: BLE001 - e.g. the message was deleted
            log.info("could not mark the previous digest superseded (%s)", e)


def resolve_channel(client, channel: str) -> str:
    """A member id (U...) means a DM: open it. Anything else is used as a channel id."""
    if channel.startswith("U"):
        return client.conversations_open(users=[channel])["channel"]["id"]
    return channel


def make_client(env: dict[str, str] | None = None):
    from slack_sdk import WebClient
    env = env if env is not None else slack_env()
    return WebClient(token=env["SLACK_BOT_TOKEN"])
