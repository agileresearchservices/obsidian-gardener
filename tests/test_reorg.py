from temporalio import activity
from temporalio.exceptions import ApplicationError
from gardener.models import DriftConfig
from gardener.planner import parse_rules
from gardener.decisions import DecisionStore
from gardener.workflows import ReorgInput
from tests.helpers import gardening

RULES = "# Rules\n\n## Folders\n- projects\n- people\n\n## Other\n- ignored\n"


def vault(tmp):
    (tmp / "projects").mkdir(); (tmp / "inbox").mkdir(); (tmp / "people").mkdir()
    (tmp / "Folder Rules.md").write_text(RULES)
    (tmp / "projects/a.md").write_text("x")
    (tmp / "projects/b.md").write_text("y")
    (tmp / "inbox/n1.md").write_text("[[a]] [[b]]")
    (tmp / "inbox/n2.md").write_text("[[a]]")
    (tmp / "inbox/n3.md").write_text("no hints")
    (tmp / "inbox/n4.md").write_text("#people/bob")
    return tmp


def test_parse_rules():
    assert parse_rules(RULES) == ["projects", "people"]


def inp(tmp_path, v, **kw):
    return ReorgInput(str(v), search_backend=kw.pop("search_backend", "local"), git_dir=str(tmp_path / "s.git"),
                      state_path=str(tmp_path / "state.db"), sync_check=False, **kw)


def strong_vault(tmp):
    """One loose note with two links and a tag that all point at projects/, one with a single link."""
    vault(tmp)
    (tmp / "inbox/n1.md").write_text("#projects\n[[a]] [[b]]")
    return tmp


async def test_a_run_moves_what_has_two_kinds_of_evidence_and_skips_the_rest(tmp_path):
    (tmp_path / "v").mkdir()
    v = strong_vault(tmp_path / "v")
    async with gardening() as run:
        res = await run(inp(tmp_path, v))
        again = await run(inp(tmp_path, v))
    got = {p.id: p.status for p in res}
    assert got == {"move:inbox/n1.md": "applied", "move:inbox/n2.md": "skipped", "move:inbox/n4.md": "skipped"}
    assert (v / "projects/n1.md").exists() and not (v / "inbox/n1.md").exists() and (v / "inbox/n2.md").exists()
    assert {p.status for p in again} == {"skipped"}                  # still there to be looked at again, still not moved


async def test_failed_reindex_does_not_stop_reorg(tmp_path):
    ran: list = []

    @activity.defn(name="index_vault_activity")
    async def broken_index(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> int:
        ran.append(1)
        raise ApplicationError("database is locked", non_retryable=True)

    (tmp_path / "v").mkdir()
    v = strong_vault(tmp_path / "v")
    async with gardening(broken_index) as run:
        res = await run(inp(tmp_path, v, search_backend="sqlite", sqlite_path=str(tmp_path / "idx.db")))
    assert {p.id for p in res} == {"move:inbox/n1.md", "move:inbox/n2.md", "move:inbox/n4.md"} and (v / "projects/n1.md").exists()
    assert ran  # the index activity really ran and failed


async def test_failed_reindex_does_not_stop_links_either(tmp_path):
    calls = []

    @activity.defn(name="index_vault_activity")
    async def broken_index(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> int:
        calls.append(1)
        raise ApplicationError("database is locked", non_retryable=True)

    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    async with gardening(broken_index) as run:
        await run(inp(tmp_path, v, mode="links", search_backend="sqlite", sqlite_path=str(tmp_path / "idx.db")))
    assert calls  # the index step ran, failed, and the run still completed


async def test_embedding_failures_are_kept_as_a_count_only_problem(tmp_path):
    @activity.defn(name="index_vault_activity")
    async def ollama_down(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> dict[str, int]:
        return {"indexed": 4, "unchanged": 0, "deleted": 0, "embed_failed": 4}

    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    async with gardening(ollama_down) as run:
        await run(inp(tmp_path, v, search_backend="sqlite", sqlite_path=str(tmp_path / "idx.db")))
    st = DecisionStore(str(tmp_path / "state.db"))
    said = [t for _, t in st.events(0)]
    st.close()
    assert len(said) == 1 and "4 note(s)" in said[0] and ".md" not in said[0]


def test_a_move_that_cannot_be_applied_does_not_take_a_slot():
    from gardener.models import Note
    from gardener.planner import plan_reorg
    notes = [Note("inbox/weak.md", "weak", links=["a"]), Note("inbox/strong.md", "strong", links=["a", "b"], tags=["projects"]),
             Note("projects/a.md", "a"), Note("projects/b.md", "b")]
    (p,) = plan_reorg(notes, DriftConfig(reorg_max_moves=1), ["projects"])
    assert p.target == "inbox/strong.md"
