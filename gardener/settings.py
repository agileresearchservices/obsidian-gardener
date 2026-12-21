"""The one place `<home>/config.json` is read and turned into DriftConfig / ReorgInput values.

  {"claude": true, "frontmatter_defaults": {...}, "frontmatter_no_default_folders": [...], "actions": [...],
   "min_confidence": {...}, "automation": "on", "sync_check": false, "inbox_folders": [...], ...}

Every consumer (a run started by hand, a scheduled run, the watcher) calls load_settings() when it needs the
values, not once at startup, so an edit to config.json applies from the next run."""
from __future__ import annotations
import json
from dataclasses import replace
from pathlib import Path
from .models import DriftConfig

KEYS = ("inbox_folders", "tag_taxonomy_note")   # plain preferences; every threshold is a built-in default


REMOVED_KEYS = ("auto_calibrate", "reject_expired", "auto_approve", "auto_approve_min_confidence", "auto_reject_below",   # ignored if
                "auto_reject_learn_after", "auto_spot_check_percent", "approval_timeout_days", "review_rejections",   # config.json
                "review_max_chars", "digest_high_confidence", "tag_new_min_notes", "tag_max_new_tags", "search_attributes",
                "reorg_min_confidence", "reorg_min_evidence", "reorg_max_moves", "reorg_hub_backlinks", "reorg_quiet_minutes",
                "reorg_neighbors", "link_max_proposals", "tag_min_tags", "tag_min_uses", "tag_min_confidence", "tag_max_per_note",
                "tag_max_notes", "tag_neighbors", "tag_max_renames")   # still has them; `doctor` says so


def load_settings(home: str | Path) -> dict:
    f = Path(home).expanduser() / "config.json"
    return json.loads(f.read_text()) if f.exists() else {}


def claude_allowed(home: str | Path) -> bool:
    """Claude is on unless config.json says `"claude": false` (`gardener setup` records the answer). A config that cannot be read, or
    holds anything but true or false, counts as off: when in doubt nothing is sent. Without a credential nothing can be sent anyway."""
    try:
        return load_settings(home).get("claude", True) is True
    except (OSError, ValueError):
        return False


def web_allowed(home: str | Path) -> bool:
    """The chat may search the web and read pages only on an explicit yes (`"web": true`, asked in setup, default no): a query or an address
    leaves this computer, and the model could put note text in it. Needs Claude on as well."""
    try:
        return claude_allowed(home) and load_settings(home).get("web", False) is True
    except (OSError, ValueError):
        return False


def calendar_allowed(home: str | Path) -> bool:
    """The chat may look at the person's Google Calendar (read-only, through Claude Code) only on an explicit yes (`"calendar": true`, asked in
    setup, default no): the dates asked for and the events that come back pass through Anthropic. Needs Claude on as well."""
    try:
        return claude_allowed(home) and load_settings(home).get("calendar", False) is True
    except (OSError, ValueError):
        return False


def _union(*lists) -> list:
    return list(dict.fromkeys(x for xs in lists for x in xs))


def drift_config(conf: dict, base: DriftConfig | None = None) -> DriftConfig:
    """`base` (flags given for this run) merged with config.json: lists are unions, flag defaults win over config defaults."""
    base = base or DriftConfig()
    return replace(
        base,
        frontmatter_defaults={**conf.get("frontmatter_defaults", {}), **base.frontmatter_defaults},
        frontmatter_no_default_folders=_union(conf.get("frontmatter_no_default_folders", []), base.frontmatter_no_default_folders),
        tag_blocklist=_union(conf.get("tag_blocklist", []), base.tag_blocklist),
        system_notes=_union(conf.get("system_notes", []), base.system_notes),
        **{k: conf[k] for k in KEYS if k in conf})


def apply_settings(inp, conf: dict):
    """A ReorgInput with config.json merged in. Idempotent."""
    return replace(
        inp,
        config=drift_config(conf, inp.config),
        actions=list(conf.get("actions", inp.actions)),
        min_confidence={**inp.min_confidence, **conf.get("min_confidence", {})},
        automation=conf.get("automation", inp.automation),  # config.json wins: one switch that cannot be overridden by a schedule's flags
        auto_max_per_run=int(conf.get("auto_max_per_run", inp.auto_max_per_run)),
        sync_check=conf.get("sync_check", inp.sync_check))
