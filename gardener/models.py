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
    ignore_dirs: list[str] = field(default_factory=lambda: [".obsidian", ".git", ".trash", "archive"])
    frontmatter_defaults: dict[str, str] = field(default_factory=dict)  # opt-in: e.g. {"status": "current"}; a required key with no default is only reported
    no_llm_folders: list[str] = field(default_factory=list)  # folders whose notes are never sent to the Anthropic API (still searched and indexed locally)
    frontmatter_no_default_folders: list[str] = field(default_factory=list)  # top-level folders where defaults are never added (e.g. a folder whose `status` means something else)


@dataclass
class DriftReport:
    note_count: int
    findings: list[Finding]


@dataclass
class PropagationPlan:
    proposals: list[Proposal]
    processed: dict[str, str]  # path -> change_hash of the exact text judged; only these are marked seen
