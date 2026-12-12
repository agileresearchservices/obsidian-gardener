"""The one place `<home>/config.json` is read and turned into DriftConfig / ReorgInput values.

  {"no_llm_folders": [...], "frontmatter_defaults": {...}, "frontmatter_no_default_folders": [...], "auto_approve": [...],
   "slack_channel": "C...", "sync_check": false, "inbox_folders": [...], "reorg_min_confidence": 0.6, ...}

Every consumer (a run started by hand, a scheduled run, the Slack bot, the watcher) calls load_settings() when it needs the
values, not once at startup, so an edit to config.json (above all a new never-send folder) applies from the next run or click."""
from __future__ import annotations
import json
from dataclasses import replace
from pathlib import Path
from .models import DriftConfig
from .privacy import relative_entry

REORG_KEYS = ("inbox_folders", "reorg_min_confidence", "reorg_min_evidence", "reorg_max_moves", "reorg_hub_backlinks",
              "reorg_quiet_minutes", "reorg_neighbors")
DIGEST_KEYS = ("digest_high_confidence",)
TAG_KEYS = ("tag_min_tags", "tag_min_uses", "tag_min_confidence", "tag_max_per_note", "tag_max_notes", "tag_neighbors",
            "tag_new_min_notes", "tag_max_new_tags", "tag_max_renames", "tag_taxonomy_note")


def load_settings(home: str | Path) -> dict:
    f = Path(home).expanduser() / "config.json"
    conf = json.loads(f.read_text()) if f.exists() else {}
    if conf.get("no_llm_folders") and conf.get("vault"):   # an absolute or ~ path in the file still protects the folder
        conf["no_llm_folders"] = [relative_entry(e, conf["vault"]) for e in conf["no_llm_folders"]]
    return conf


def _union(*lists) -> list:
    return list(dict.fromkeys(x for xs in lists for x in xs))


def drift_config(conf: dict, base: DriftConfig | None = None) -> DriftConfig:
    """`base` (flags given for this run) merged with config.json: lists are unions, flag defaults win over config defaults."""
    base = base or DriftConfig()
    return replace(
        base,
        no_llm_folders=_union(conf.get("no_llm_folders", []), base.no_llm_folders),
        frontmatter_defaults={**conf.get("frontmatter_defaults", {}), **base.frontmatter_defaults},
        frontmatter_no_default_folders=_union(conf.get("frontmatter_no_default_folders", []), base.frontmatter_no_default_folders),
        tag_blocklist=_union(conf.get("tag_blocklist", []), base.tag_blocklist),
        system_notes=_union(conf.get("system_notes", []), base.system_notes),
        **{k: conf[k] for k in (*REORG_KEYS, *TAG_KEYS, *DIGEST_KEYS) if k in conf})


def _vault_relative(cfg: DriftConfig, vault: str) -> DriftConfig:
    return replace(cfg, no_llm_folders=[relative_entry(e, vault) for e in cfg.no_llm_folders])


def apply_settings(inp, conf: dict):
    """A ReorgInput with config.json merged in. Idempotent."""
    return replace(
        inp,
        config=_vault_relative(drift_config(conf, inp.config), inp.vault_path),
        auto_approve=_union(conf.get("auto_approve", []), inp.auto_approve),
        auto_approve_min_confidence={**conf.get("auto_approve_min_confidence", {}), **inp.auto_approve_min_confidence},
        search_attributes=bool(conf.get("search_attributes", inp.search_attributes)),
        automation=conf.get("automation", inp.automation),  # config.json wins: one switch that cannot be overridden by a schedule's flags
        auto_max_per_run=int(conf.get("auto_max_per_run", inp.auto_max_per_run)),
        auto_calibrate=bool(conf.get("auto_calibrate", inp.auto_calibrate)),
        auto_spot_check_percent=int(conf.get("auto_spot_check_percent", inp.auto_spot_check_percent)),
        auto_reject_below={**conf.get("auto_reject_below", {}), **inp.auto_reject_below},
        auto_reject_learn_after=inp.auto_reject_learn_after or int(conf.get("auto_reject_learn_after", 0)),
        reject_expired=inp.reject_expired or bool(conf.get("reject_expired", False)),
        approval_timeout_days=int(conf.get("approval_timeout_days", inp.approval_timeout_days)),
        slack_channel=inp.slack_channel or conf.get("slack_channel", ""),
        sync_check=conf.get("sync_check", inp.sync_check))
