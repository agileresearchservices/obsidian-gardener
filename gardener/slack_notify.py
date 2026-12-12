"""Slack messages for Gardener: what is waiting for approval, and how an apply went.

Disclosure rule (decided with the user): titles, the action and a short one-line reason only. Never addendum text or
note content, and nothing about notes in `no_llm_folders`; those proposals are summarised as a count and can only be
decided in the CLI. Tokens come from the environment or ~/.gardener/slack.env (never from chat or the repo)."""
from __future__ import annotations
import contextlib, fcntl, json, logging, os
from collections import Counter, defaultdict
from pathlib import Path
from .decisions import HIGH_BUTTON_KINDS, KIND_ORDER, RISKY_KINDS, digest_key, digest_label, needs_review_first, cli_only
from .models import DriftConfig, Proposal
from .privacy import is_private
from .rawio import write_atomic
from .paths import HOME

log = logging.getLogger(__name__)
ENV_FILE = f"{HOME}/slack.env"
DIGEST_FILE = f"{HOME}/digest.json"  # where the live digest message is (channel id + ts), so a newer one can supersede it
MAX_GROUPS, MAX_ROWS, MAX_REASON, TEXT_BUDGET = 8, 18, 140, 2800  # ordinary rows are limited to MAX_GROUPS; risky ones (moves, addenda, new tags) always show, up to MAX_ROWS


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


def esc(s: object) -> str:
    """Slack reads <...> as links and mentions. Note names, values and model-written reasons must show as plain characters."""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _title(path: str) -> str:
    return esc(path.rsplit("/", 1)[-1].removesuffix(".md"))


def _short(s: str) -> str:
    s = " ".join(s.split())
    return esc(s if len(s) <= MAX_REASON else s[:MAX_REASON - 1] + "…")


def _value_parts(ps: list[Proposal]) -> list[str] | None:
    """For tags, renames and moves the row names the VALUE being decided (which tag, which rename, which folder), then the notes."""
    by: dict[str, list[str]] = defaultdict(list)
    for p in ps:
        d = p.payload
        if p.action == "add_tag":
            by[f"#{esc(d.get('tag', '?'))}"].append(_title(p.target))
        elif p.action == "rename_tag":
            by[f"#{esc(d.get('old', '?'))} → #{esc(d.get('new', '?'))}"].append(_title(p.target))
        elif p.action == "move":
            by["→ " + (esc(d.get("to", "?").rsplit("/", 1)[0]) + "/" if "/" in d.get("to", "") else "vault root")].append(_title(p.target))
        else:
            return None
    return [f"• *{v}* ({len(ts)} note{'s' * (len(ts) != 1)}): " + ", ".join(ts[:12]) + (f", …+{len(ts) - 12}" if len(ts) > 12 else "")
            for v, ts in sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0]))]


def _group_body(ps: list[Proposal], budget: int = TEXT_BUDGET) -> str:
    """Every title in the group, as many as fit Slack's text limit. A group whose proposals all share one reason
    shows that reason once and lists the titles compactly; otherwise one line per proposal."""
    reasons = {_short(p.reason) for p in ps}
    vp = _value_parts(ps)
    if vp is not None:
        head, parts, sep, fmt = "", vp, "\n", (lambda x: x)
    elif len(reasons) == 1 and len(ps) > 1:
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
    return "• " + " | ".join(map(esc, bits)) + f"\n   {_short(p.reason)}"


def build_details_messages(label: str, ps: list[Proposal], chunk: int = 600, per_message: int = 40) -> list[tuple[str, list[dict]]]:
    """The full list for one group. Slack collapses any text block over ~700 characters behind "Show more", so the list is
    split into short blocks (each fully visible) and into as many thread replies as needed (Slack allows 50 blocks each)."""
    texts, cur = [], f"*{esc(label)}* ({len(ps)} proposals)\n"
    for p in ps:
        line = detail_line(p)[:500]
        if len(cur) + len(line) + 1 > chunk:
            texts.append(cur); cur = ""
        cur += line + "\n"
    texts.append(cur)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": t}} for t in texts]
    return [(f"Details: {esc(label)}", blocks[i:i + per_message]) for i in range(0, len(blocks), per_message)]


def _button(text: str, action_id: str, key: str, style: str = "") -> dict:
    b = {"type": "button", "text": {"type": "plain_text", "text": text[:75]}, "action_id": action_id, "value": json.dumps({"k": key})[:1900]}
    return {**b, "style": style} if style else b


def digest_layout(pending: list[Proposal], cfg: DriftConfig) -> tuple[dict[str, list[Proposal]], list[str], list[str], int]:
    """(groups by digest key, the keys that get a row, the keys the all-high button covers, how many proposals are private).
    Risky kinds (moves, addenda, new tags, the taxonomy note) always get a row; ordinary ones fill the remaining MAX_GROUPS."""
    vis, hidden = split_visible(pending, cfg)
    groups: dict[str, list[Proposal]] = {}
    for p in vis:
        groups.setdefault(digest_key(p, cfg.digest_high_confidence), []).append(p)

    def risky(k: str) -> bool:
        return k.startswith("g:") or k.split(":", 1)[0] in RISKY_KINDS

    def rank(k: str):
        if k.startswith("g:"):
            return (1, 0, 0, -len(groups[k]), k)
        kind, tier = k.split(":", 1)
        return (0, KIND_ORDER.index(kind), tier != "high", 0, k)

    ordered = sorted(groups, key=rank)
    plain = [k for k in ordered if not risky(k)][:MAX_GROUPS]
    rows = [k for k in ordered if risky(k)][:MAX_ROWS - len(plain)] + plain
    rows = sorted(rows, key=rank)
    bulk_high = [k for k in rows if not k.startswith("g:") and k.endswith(":high") and k.split(":")[0] in HIGH_BUTTON_KINDS]
    return groups, rows, bulk_high, hidden


def digest_shown(pending: list[Proposal], cfg: DriftConfig) -> dict[str, list[str]]:
    """{button key: ids of the proposals that row (or the all-high button) displays}. A click decides exactly these, no more."""
    groups, rows, bulk_high, _ = digest_layout(pending, cfg)
    shown = {k: [p.id for p in groups[k]] for k in rows}
    if len(bulk_high) >= 2:
        shown["all:high"] = [p.id for k in bulk_high for p in groups[k]]
    return shown


def build_digest_message(pending: list[Proposal], cfg: DriftConfig, note: str = "", opened: frozenset | set = frozenset()) -> tuple[str, list[dict]]:
    """ONE message for everything waiting, from every open approval workflow. Proposals are grouped by kind (all links
    together, not one row per note) and split by confidence; rows name the value being decided (the tag, the rename, the folder).
    Low-confidence rows and brand-new tags show Approve only after their Details were opened (`opened`). Buttons carry a key;
    what a click decides is the id set recorded for this message (digest_shown), not whatever matches at click time."""
    groups, rows, bulk_high, hidden = digest_layout(pending, cfg)
    shown_n = len(pending) - hidden                      # private proposals are not waiting for anyone: never counted in the header
    text = f"Gardener: {shown_n} proposal{'s' * (shown_n != 1)} waiting for review" if shown_n > 0 else "Gardener: nothing waiting for review"
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": text[:150]}}]
    if note:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note[:2900]}]})
    n_high = sum(len(groups[k]) for k in bulk_high)
    if len(bulk_high) >= 2:
        blocks.append({"type": "actions", "elements": [_button(f"Approve all high-confidence ({n_high})", "gardener_approve", "all:high", "primary")]})
    for k in rows:
        ps = groups[k]
        notes_n = len({p.target for p in ps})
        label = digest_label(k)
        head = f"*{esc(label)}* ({len(ps)}" + (f" across {notes_n} notes)" if k[:2] != "g:" and notes_n < len(ps) else ")")
        guarded = needs_review_first(k) and k not in opened
        buttons = ([_button(f"Approve {len(ps)}", "gardener_approve", k, "primary")] if not guarded and not cli_only(k) else []) + \
            [_button("Reject", "gardener_reject", k, "danger"), _button("Details" + (" (to approve)" if guarded and not cli_only(k) else ""), "gardener_details", k)]
        body = _group_body(ps, TEXT_BUDGET - 120 if cli_only(k) else TEXT_BUDGET) + ("\n_The text is not sent to Slack: read and approve with `gardener approve list`._" if cli_only(k) else "")
        blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": (head + "\n" + body)[:2900]}},
                   {"type": "actions", "elements": buttons}]
    notes = []
    left = len(groups) - len(rows)
    if left > 0:
        notes.append(f"{left} more group(s) not shown here: `python -m gardener.approve list <workflow-id>`")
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
        k = ("applied" if s == "applied" else "already applied" if s == "already_applied"
             else "partly applied" if s.startswith(("applied+", "already_applied+")) else "skipped")
        counts[k] = counts.get(k, 0) + 1
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing to apply"
    if halted:
        if ": " in halted:   # what follows names files, which may be in a private folder
            halted = halted.split(": ", 1)[0] + " (file names are not sent to Slack)"
        halted = esc(halted)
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


@contextlib.contextmanager
def _locked(path: Path):
    """An exclusive lock for the read-modify-write of digest.json: two jobs posting at once must not both supersede the same message."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def digest_state(path: str = "") -> dict:
    """{"channel", "ts", "shown": {key: [ids]}, "opened": [keys]} of the live digest, or {}."""
    try:
        return json.loads(Path(path or DIGEST_FILE).expanduser().read_text())
    except (OSError, ValueError):
        return {}


def update_digest(ts: str, shown: dict[str, list[str]] | None = None, open_key: str = "", path: str = "") -> dict:
    """Change the live digest's record under the lock: replace what it shows and/or note that a row's Details were opened."""
    f = Path(path or DIGEST_FILE).expanduser()
    with _locked(f):
        st = digest_state(path)
        if st.get("ts") != ts:
            return st
        if shown is not None:
            st["shown"] = shown
        if open_key and open_key not in st.get("opened", []):
            st["opened"] = [*st.get("opened", []), open_key]
        try:
            write_atomic(f, json.dumps(st).encode())
        except OSError as e:
            log.warning("could not update the digest record (%s)", e)
        return st


def remember_digest(client, channel_id: str, ts: str, path: str = "", shown: dict[str, list[str]] | None = None) -> None:
    """Record where the live digest is and what its buttons decide, and turn the previous one into a one-line "superseded"
    note, so only the newest message has buttons. Best effort: a failure here never matters to the caller."""
    f = Path(path or DIGEST_FILE).expanduser()
    with _locked(f):
        prev = digest_state(path) or None
        try:
            write_atomic(f, json.dumps({"channel": channel_id, "ts": ts, "shown": shown or {}, "opened": []}).encode())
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
