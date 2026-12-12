"""CLI approval channel.
  gardener approve list [<id>-approve] [--full]       grouped view (one decision per group) of one approval, or of every open one; --full lists every proposal
  gardener approve yes|no [<id>-approve] <proposal_id>...   (ids may be prefixes ending in '*', e.g. 'move:inbox/*')
  gardener approve yes|no [<id>-approve] --group <text>     every proposal whose group label contains <text>
  gardener approve yes|no [<id>-approve] --all              everything that is waiting (in that approval, or in all open ones)
  python -m gardener.approve stats [--state ~/.gardener/state.db]    approved/rejected/auto counts per action
  python -m gardener.approve log [--since 7d] [--all] [--state ...]    what automation applied (and dry-run "would" rows), per item
  python -m gardener.approve summary [--since 7d] [--state ...]        counts of everything automatic and of your own decisions
  python -m gardener.approve why <key-or-note-path> [--state ...]      everything recorded about a proposal: evidence, score, scopes, rule
  python -m gardener.approve review [--vault ~/Vault] [--limit 20]  have the LLM annotate your rejections (needs review_rejections: true; advice only)
  python -m gardener.approve reset <planning-workflow-id> [--dry-run]  re-run a finished planning run from just before its first planning step
  python -m gardener.approve calibrate [--state ...]                   how well each action's confidence predicts your decisions
  python -m gardener.approve suppressed [--limit N] [--state ...]    what floors and learned patterns dropped, with the reason
  python -m gardener.approve release <key-or-exact-scope> [--dry-run] [--state ...]  forget those rejections/suppressions (e.g. add_tag|tag:ai)"""
import asyncio, json, os, sys, time
from collections import defaultdict
from temporalio.client import Client
from .decisions import DecisionStore, group_label
from .workflows import ApprovalWorkflow, Decision
from . import paths


def describe(p) -> str:
    d = p.payload
    if p.action == "add_addendum":
        return f"[{d['impact']}] (under: {d.get('section') or 'end of note'}) {d['text']}"
    if p.action == "set_frontmatter":
        return f"set {d['set']}"
    if p.action == "add_tag":
        return f"#{d['tag']}"
    if p.action == "rename_tag":
        return f"#{d['old']} -> #{d['new']}"
    if p.action == "write_taxonomy":
        return f"new note with {d['tags']} tags"
    return str(d.get("to") or d.get("link") or d.get("text") or "")


def render_groups(pending, full: bool = False) -> str:
    groups: dict[str, list] = defaultdict(list)
    for p in pending:
        groups[group_label(p)].append(p)
    out = []
    for label, ps in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        out.append(f"== {label}  ({len(ps)} proposal{'s' * (len(ps) != 1)}; approve all: --group '{label}')")
        shown = ps if full or len(ps) <= 3 else ps[:3]
        for p in shown:
            out.append(f"   {p.id}\t{p.confidence}\t{p.reason}\n      -> {describe(p)}")
        if len(shown) < len(ps):
            out.append(f"   ... and {len(ps) - len(shown)} more (--full to list)")
    return "\n".join(out)


def pick_ids(pending, patterns: list[str], group: str = "") -> list[str]:
    ids = []
    for p in pending:
        if group and group.lower() in group_label(p).lower():
            ids.append(p.id)
    for pat in patterns:
        ids += [p.id for p in pending if (p.id.startswith(pat[:-1]) if pat.endswith("*") else p.id == pat)]
    return list(dict.fromkeys(ids))


async def decide_cli(client, argv: list[str]) -> str:
    """list | yes | no, for one approval workflow (`<id>-approve` as the first argument) or, with no id, for EVERY open approval.
    yes/no select by proposal id or `prefix*`, by --group <text>, or everything shown with --all."""
    from .digest import pending_by_wf
    cmd, rest = argv[0], argv[1:]
    if rest and rest[0].endswith("-approve"):
        wf, rest = rest[0], rest[1:]
        try:
            pend = {wf: await client.get_workflow_handle(wf).query(ApprovalWorkflow.pending)}
        except Exception as e:  # noqa: BLE001 - unknown or finished workflow
            return f"cannot read {wf} ({type(e).__name__}); `gardener approve list` shows the open approvals"
    else:
        pend = await pending_by_wf(client)
    pend = {w: ps for w, ps in pend.items() if ps}
    if cmd == "list":
        text = "\n\n".join((f"== {w}\n" if len(pend) > 1 else "") + render_groups(ps, "--full" in rest) for w, ps in pend.items())
        return text or "nothing pending"
    group = ""
    if "--group" in rest:
        i = rest.index("--group")
        group = rest[i + 1]
        rest = rest[:i] + rest[i + 2:]
    everything = "--all" in rest
    patterns = [r for r in rest if r != "--all"]
    if not (everything or patterns or group):
        return f"say what to {'approve' if cmd == 'yes' else 'reject'}: proposal ids or 'prefix*', --group <text>, or --all (see `gardener approve list`)"
    sent = approvals = 0
    left: dict[str, int] = {}
    for w, ps in pend.items():
        ids = [p.id for p in ps] if everything else pick_ids(ps, patterns, group)
        if ids:
            await client.get_workflow_handle(w).signal(ApprovalWorkflow.decide, Decision(ids, cmd == "yes"))
            sent += len(ids); approvals += 1
            if len(ids) < len(ps):
                left[w] = len(ps) - len(ids)
    if not sent:
        return "nothing matched; `gardener approve list` shows what is waiting"
    out = f"sent {cmd} for {sent} proposal(s)" + (f" across {approvals} approvals" if approvals > 1 else "")
    for w, n in left.items():   # a run applies only when all of it is decided, which is not obvious
        out += f"\n{n} still waiting in {w}: nothing from that run changes until they are decided (`gardener approve no {w} --all` rejects the rest)"
    return out


async def main(argv: list[str]) -> None:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    if argv[0] == "stats":
        path = argv[argv.index("--state") + 1] if "--state" in argv else paths.STATE
        store = DecisionStore(path)
        rows, extra = store.stats(), store.stats_extra()
        print(f"{'action':<16}{'approved':>9}{'rejected':>9}{'auto':>6}{'approval rate':>15}{'suppressed':>12}{'stale':>7}{'min conf':>10}")
        for action, a, r, au in rows:
            human = (a or 0) + (r or 0)
            e = extra.get(action, {})
            lo = f"{e['min_conf']:.2f}" if e.get("min_conf") is not None else "-"
            print(f"{action:<16}{a or 0:>9}{r or 0:>9}{au or 0:>6}{(f'{(a or 0) / human:.0%}' if human else '-'):>15}"
                  f"{e.get('suppressed', 0):>12}{e.get('auto_rejected', 0):>7}{lo:>10}")
        return
    if argv[0] in ("why", "calibrate"):
        rest = argv[1:]
        path = paths.STATE
        if "--state" in rest:
            i = rest.index("--state"); path = rest[i + 1]; rest = rest[:i] + rest[i + 2:]
        store = DecisionStore(path)
        if argv[0] == "calibrate":
            for action, *_ in store.stats():
                table, best = store.calibration(action)
                print(f"{action}: " + (f"safe to auto-approve from confidence {best:.2f}" if best is not None else "not enough of your decisions yet (needs 20+ with a 95% lower bound)"))
                for t, n, k, lb in table[-6:]:
                    print(f"    >= {t:.2f}: {k}/{n} approved, lower bound {lb:.0%}")
            return
        rows = store.why(" ".join(rest))
        if not rows:
            print("nothing recorded for that key or note (a proposal is recorded once its whole run is decided; "
                  "`gardener approve list --full` shows what is waiting)")
        for r in rows:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"]))
            conf = f"{r['confidence']:.2f}" if r["confidence"] is not None else "-"
            print(f"{when}  {r['decision']:<14}{r['action']:<16}conf {conf}  {r['key']}")
            if r["reason"]:
                print(f"    reason: {r['reason']}")
            if r.get("review"):
                print(f"    review: {r['review']['gap']}: {r['review']['explanation']}" + (f" (suggestion: {r['review']['suggestion']})" if r["review"]["suggestion"] else ""))
            if r["evidence"]:
                print(f"    evidence: {json.dumps(r['evidence'], sort_keys=True)}")
            print(f"    scopes: {', '.join(r['scopes']) or '-'}")
        return
    if argv[0] in ("log", "summary"):
        rest = argv[1:]
        path = rest[rest.index("--state") + 1] if "--state" in rest else paths.STATE
        since = rest[rest.index("--since") + 1] if "--since" in rest else "7d"
        days = float(since.rstrip("dD") or 7) if since[-1:] in "dD" else float(since)
        store = DecisionStore(path)
        cutoff = time.time() - days * 86400
        if argv[0] == "summary":
            from .decisions import summary_text
            print(summary_text(store.summary(cutoff), int(days)) or f"nothing automatic in the last {int(days)} days")
            return
        rows = store.audit(cutoff, ("auto", "would_auto", "auto_rejected", "suppressed", "would_suppress") if "--all" in rest else ("auto", "would_auto"))
        for ts, decision, action, target, conf, key in rows:
            print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))}  {decision:<14}{action:<16}{(f'{conf:.2f}' if conf is not None else '-'):>5}  {target or key}")
        print(f"{len(rows)} item(s) in the last {int(days)} days" if rows else f"nothing in the last {int(days)} days")
        return
    if argv[0] in ("suppressed", "release"):
        rest = argv[1:]
        path = paths.STATE
        if "--state" in rest:
            i = rest.index("--state"); path = rest[i + 1]; rest = rest[:i] + rest[i + 2:]
        store = DecisionStore(path)
        if argv[0] == "release":
            dry = "--dry-run" in rest
            text = ' '.join(a for a in rest if a != "--dry-run")
            try:
                n = store.release(text, dry_run=dry)
                print(f"would release {n} row(s)" if dry else f"released {n} row(s); they may be proposed again")
            except ValueError as e:
                print(e)
            return
        limit = 50
        if "--limit" in rest:
            i = rest.index("--limit"); limit = int(rest[i + 1])
        rows = store.suppressed(limit)
        for key, action, reason, conf, ts in rows:
            print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))}  {action:<14}{(f'{conf:.2f}' if conf is not None else '-'):>5}  {key}\n      {reason}")
        print(f"{len(rows)} suppressed" if rows else "nothing suppressed")
        return
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    if argv[0] == "reset":
        from .reset import reset
        print(await reset(client, argv[1], "--dry-run" in argv))
        return
    if argv[0] == "review":
        from .workflows import SLOW_QUEUE, ReviewInput, ReviewRejectionsWorkflow
        vault = argv[argv.index("--vault") + 1] if "--vault" in argv else (paths.vault_default() or sys.exit("no vault: pass --vault or run `gardener init`"))
        limit = int(argv[argv.index("--limit") + 1]) if "--limit" in argv else 20
        counts = await client.execute_workflow(
            ReviewRejectionsWorkflow.run, ReviewInput(paths.HOME, os.path.expanduser(vault), limit),
            id=f"gardener-review-{int(time.time())}", task_queue=SLOW_QUEUE)
        print(f"reviewed {sum(counts.values())} rejection(s): {counts}" if counts else "nothing reviewed (review_rejections is off, or no new rejections)")
        return
    print(await decide_cli(client, argv))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
