"""Shared data model. Everything the agent wants to change is a Proposal;
nothing is written to the vault except approved Proposals."""
from __future__ import annotations
from dataclasses import dataclass, field
from .paths import HOME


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
class Proposal:
    id: str
    action: str  # move | add_link | add_addendum | set_frontmatter | add_tag | rename_tag | write_taxonomy
    target: str
    reason: str  # one line, required
    payload: dict = field(default_factory=dict)
    confidence: float = 1.0
    status: str = "pending"  # pending | approved | rejected | applied
    evidence: dict = field(default_factory=dict)  # the numbers behind the proposal (signals, score, shares): never note text; shown by `approve why`


@dataclass
class DriftConfig:
    inbox_folders: list[str] = field(default_factory=lambda: ["inbox", "unsorted", "misc"])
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
    digest_high_confidence: float = 0.8  # Slack digest: bulk kinds at or above this confidence go in the "approve all high-confidence" button
    tag_min_tags: int = 2  # tags mode: only notes with fewer tags than this get proposals
    tag_min_uses: int = 3  # tags mode: a tag is vocabulary once this many notes use it
    tag_min_confidence: float = 0.6  # tags mode: combined score of the agreeing signals (at least two are always required)
    tag_max_per_note: int = 3  # tags mode: at most this many tags proposed per note
    tag_max_notes: int = 25  # tags mode: at most this many notes per run, most confident first (a backlog drains over runs)
    tag_neighbors: int = 8  # tags mode: how many nearest notes (embedding index) vote for a tag
    tag_new_min_notes: int = 3  # tags mode: a word in this many note titles may become a new tag
    tag_max_new_tags: int = 5  # tags mode: at most this many new tags per run
    tag_max_renames: int = 100  # tags mode: at most this many rename_tag proposals per run
    system_notes: list[str] = field(default_factory=lambda: ["Folder Rules.md", "Tag Taxonomy.md"])  # Gardener's own notes: never proposed for frontmatter changes
    tag_taxonomy_note: str = "Tag Taxonomy.md"  # tags mode: optional note at the vault root: canonical tags, aliases, never-use tags
    tag_blocklist: list[str] = field(default_factory=list)  # tags mode: never proposed


@dataclass
class AutoRejectResult:
    kept: list[Proposal]
    new: dict[str, int] = field(default_factory=dict)  # newly dropped, counted by "<action> (<below floor|learned>)": counts only, safe for Slack


@dataclass
class PropagationPlan:
    proposals: list[Proposal]
    processed: dict[str, str]  # path -> change_hash of the exact text judged; only these are marked seen


@dataclass
class ReorgInput:
    """Everything one planning run needs. A scheduled run carries only paths and flags plus `home`; the settings in
    <home>/config.json are merged in when the run starts (settings.apply_settings), so they never go stale."""
    vault_path: str
    rules_note: str = "Folder Rules.md"
    config: DriftConfig | None = None
    approval_timeout_days: int = 14
    git_dir: str = ""  # set to also apply approved moves in batches
    batch_size: int = 5
    mode: str = "reorg"  # reorg | links | frontmatter | propagate | tags
    min_score: float | None = None  # None = the search backend's default (sqlite 0.45)
    max_links_per_note: int = 5
    search_backend: str = "sqlite"  # sqlite is the search backend; "local" is an in-memory test double
    sqlite_path: str = f"{HOME}/index.db"  # index file; keep it outside the vault
    ollama_url: str = "http://localhost:11434"  # embeddings via Ollama; if unreachable the index degrades to FTS5-only (and retries)
    embed_model: str = "nomic-embed-text"
    llm_model: str = ""  # set (llm.DEFAULT_MODEL) to have Claude judge each link proposal; "" = heuristics only
    batch_poll_minutes: int = 5
    batch_max_wait_hours: int = 25  # batches expire after 24h; give up (keep heuristics) shortly after
    llm_min_value: int = 4
    state_path: str = ""  # durable state DB outside the vault: propagation baseline, rejected proposals, decision log ("" = none)
    slack_channel: str = ""  # channel id, or a member id (U...) for a DM; "" = no Slack notifications (tokens come from the environment, never from here)
    search_attributes: bool = False  # True: tag runs with GardenerJob/GardenerAction/GardenerOutcome (the worker registers them first)
    automation: str = "on"  # "on" | "dry-run" (log what auto-approve/auto-reject would do, act on nothing) | "off" (all automation disabled)
    auto_calibrate: bool = False  # True: an action auto-approves only once your own decisions show its confidence is reliable (Wilson lower bound >= 0.95, N >= 20); see `approve calibrate`
    auto_spot_check_percent: int = 10  # this share of otherwise auto-approvable proposals still goes to a human, to keep measuring precision
    auto_max_per_run: int = 20  # most proposals one planning run may auto-approve per action; the rest wait for a human
    auto_reject_below: dict[str, float] = field(default_factory=dict)  # per-action confidence floors: below it a proposal is dropped before anyone is asked (not remembered as rejected)
    auto_reject_learn_after: int = 0  # >0: a pattern (folder/tag/link/destination) rejected this many times and never approved stops being proposed
    reject_expired: bool = False  # True: a proposal nobody answers within approval_timeout_days is rejected for good instead of coming back
    auto_approve_min_confidence: dict[str, float] = field(default_factory=dict)  # per-action floors for auto_approve (decisions.AUTO_FLOOR holds the defaults)
    auto_approve: list[str] = field(default_factory=list)  # action names approved without asking; only decisions.AUTO_SAFE ones are honoured, each above its confidence floor
    sync_check: bool = True  # False for a vault that is not on iCloud/Dropbox: skip the quiet-period wait between batches (a conflict-copy check still runs)
    propagate_quiet_minutes: int = 10  # propagate mode: skip notes edited more recently than this (autosave)
    propagate_max_notes: int = 20  # propagate mode: at most this many changed notes (API calls) per run
    propagate_include_existing: bool = False  # propagate mode: treat every note as changed on the very first run
    llm_cache_path: str = ""  # verdict cache file (outside the vault); "" = judge every pair every run
    home: str = ""  # the ~/.gardener directory; when set, config.json there is merged in at the start of the run
