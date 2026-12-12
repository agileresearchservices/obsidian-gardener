"""Start a Gardener run (after a pre-flight check) and print its workflow id.

  python -m gardener.run propagate --vault ~/Vault --llm claude-haiku-5-5 --apply
  python -m gardener.run links|frontmatter|reorg ...        --home ~/.gardener holds index, state, cache and snapshots

Then review with `python -m gardener.approve list <id>-approve` and approve with `... yes <id>-approve <proposal-id>...`
(planning finishes on its own; the proposals wait in the `<id>-approve` workflow).
Nothing is written to the vault unless a proposal is approved (and never with --preview)."""
from __future__ import annotations
import argparse, asyncio, os, sys, uuid
from pathlib import Path
from temporalio.client import Client
from . import preflight
from .llm import DEFAULT_MODEL
from .models import DriftConfig, ReorgInput
from .settings import apply_settings, load_settings
from .workflows import SLOW_QUEUE, ReorgPlanWorkflow
from .paths import HOME, vault_arg


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("mode", choices=["reorg", "links", "frontmatter", "propagate", "tags"])
    vault_arg(ap)
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--llm", nargs="?", const=DEFAULT_MODEL, default="", metavar="MODEL",
                    help=f"have Claude judge proposals (sends note excerpts to the Anthropic API); default model {DEFAULT_MODEL}")
    ap.add_argument("--apply", action="store_true", help="apply approved proposals (the default; kept so existing schedules and scripts keep working)")
    ap.add_argument("--preview", action="store_true", help="plan only: an approved proposal is recorded but never written to the vault")
    ap.add_argument("--min-score", type=float, default=None)
    ap.add_argument("--include-existing", action="store_true", help="propagate: treat every note as changed on the first run")
    ap.add_argument("--no-llm-folder", action="append", default=[], metavar="FOLDER", help="never send notes under FOLDER to the API (repeatable)")
    ap.add_argument("--fm-default", action="append", default=[], metavar="KEY=VALUE", help="frontmatter mode: add KEY: VALUE where a required key is missing (opt-in)")
    ap.add_argument("--auto-approve", action="append", default=[], metavar="ACTION", help="approve this action without asking; only set_frontmatter, rename_tag, add_tag, add_link, move and add_addendum are honoured")
    ap.add_argument("--slack-channel", default="", help="post proposals/results to this channel id (or member id U... for a DM); default: config.json slack_channel")
    ap.add_argument("--quiet-minutes", type=int, default=10)
    ap.add_argument("--max-notes", type=int, default=20)
    ap.add_argument("--rules-note", default="Folder Rules.md", help="reorg: the note listing allowed folders")
    ap.add_argument("--skip-preflight", action="store_true")
    return ap


def flags_to_input(a: argparse.Namespace) -> ReorgInput:
    """The input described by the command-line flags alone (paths under --home), without config.json. Schedules use this:
    config.json is merged in when each run starts, so it is never baked into the schedule."""
    home = Path(a.home).expanduser()
    return ReorgInput(
        vault_path=str(Path(a.vault).expanduser()), mode=a.mode, home=str(home), rules_note=a.rules_note,
        sqlite_path=str(home / "index.db"), ollama_url=a.ollama_url, llm_model=a.llm or "",
        llm_cache_path=str(home / "verdicts.db") if a.llm else "",
        state_path=str(home / "state.db"), auto_approve=list(a.auto_approve), slack_channel=a.slack_channel,
        git_dir="" if a.preview else str(home / "snapshots.git"), min_score=a.min_score,
        propagate_include_existing=a.include_existing, propagate_quiet_minutes=a.quiet_minutes, propagate_max_notes=a.max_notes,
        config=DriftConfig(no_llm_folders=list(a.no_llm_folder),
                           frontmatter_defaults=dict(kv.split("=", 1) for kv in a.fm_default)))


def build_input(a: argparse.Namespace) -> ReorgInput:
    """flags + config.json, for a run started by hand (preflight needs the merged values up front)."""
    return apply_settings(flags_to_input(a), load_settings(a.home))


async def main(argv: list[str]) -> int:
    ap = make_parser()
    a = ap.parse_args(argv)
    uses_llm = bool(a.llm) or a.mode == "propagate"
    if a.mode == "propagate" and not a.llm:
        a.llm = DEFAULT_MODEL
    inp = build_input(a)
    if not a.skip_preflight:
        checks = await preflight.run(inp.vault_path, inp.sqlite_path, a.ollama_url, "nomic-embed-text", uses_llm,
                                     a.llm or DEFAULT_MODEL, not a.preview, inp.state_path, inp.llm_cache_path, inp.git_dir,
                                     slack=bool(inp.slack_channel), private=inp.config.no_llm_folders)
        print(preflight.render(checks))
        if any(c.level == preflight.FAIL for c in checks):
            print("\nNOT READY; nothing started.")
            return 1
    client = await Client.connect(os.getenv("TEMPORAL_ADDRESS", "localhost:7233"))
    wid = f"gardener-{a.mode}-{uuid.uuid4().hex[:8]}"
    await client.start_workflow(ReorgPlanWorkflow.run, inp, id=wid, task_queue=SLOW_QUEUE)
    print(f"\nstarted {wid}. Proposals, if any, wait in the approval workflow {wid}-approve.\n  review:  gardener approve list\n  decide:  gardener approve yes --group <text>   (or ids, 'prefix*', --all; `no` rejects)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
