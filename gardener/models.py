"""Shared data model. Everything the agent wants to change is a Proposal;
nothing is written to the vault except approved Proposals."""
from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class Note:
    path: str  # vault-relative, posix
    title: str
    links: list[str] = field(default_factory=list)  # outgoing wikilink targets (lowercased stems)
    tags: list[str] = field(default_factory=list)
    frontmatter: dict = field(default_factory=dict)
    size: int = 0
    body: str = ""  # text without frontmatter; filled by scan_vault


@dataclass
class Finding:
    kind: str  # orphan | oversized_folder | inbox_dump | missing_frontmatter
    path: str
    detail: str


@dataclass
class Proposal:
    id: str
    action: str  # move | add_link | add_addendum | set_frontmatter
    target: str
    reason: str  # one line, required
    payload: dict = field(default_factory=dict)
    confidence: float = 1.0
    status: str = "pending"  # pending | approved | rejected | applied


@dataclass
class DriftConfig:
    max_folder_notes: int = 40
    inbox_folders: list[str] = field(default_factory=lambda: ["inbox", "unsorted", "misc"])
    max_inbox_notes: int = 10
    required_frontmatter: list[str] = field(default_factory=lambda: ["status"])
    ignore_dirs: list[str] = field(default_factory=lambda: [".obsidian", ".git", ".trash", "archive"])  # planners (reorg, frontmatter, links, propagate) skip these
    index_ignore_dirs: list[str] = field(default_factory=lambda: [".obsidian", ".git", ".trash"])  # the search index skips only system folders: archived notes stay searchable
    frontmatter_defaults: dict[str, str] = field(default_factory=dict)  # opt-in: e.g. {"status": "current"}; a required key with no default is only reported
    no_llm_folders: list[str] = field(default_factory=list)  # folders whose notes are never sent to the Anthropic API (still searched and indexed locally)
    frontmatter_no_default_folders: list[str] = field(default_factory=list)  # top-level folders where defaults are never added (e.g. a folder whose `status` means something else)
    reorg_min_confidence: float = 0.6  # reorg: the winning folder must hold at least this share of the evidence
    reorg_min_evidence: float = 1.0  # reorg: total evidence (links + tags + similar-note weight) needed before proposing a move
    reorg_max_moves: int = 10  # reorg: at most this many moves per run, most confident first
    reorg_hub_backlinks: int = 3  # reorg: a loose root note linked from this many notes is a hub and stays put
    reorg_quiet_minutes: int = 0  # reorg: skip notes edited more recently than this (set ~10 in config.json to dodge autosave)
    reorg_neighbors: int = 8  # reorg: how many nearest notes (embedding index) vote for a folder


@dataclass
class DriftReport:
    note_count: int
    findings: list[Finding]


@dataclass
class PropagationPlan:
    proposals: list[Proposal]
    processed: dict[str, str]  # path -> change_hash of the exact text judged; only these are marked seen
