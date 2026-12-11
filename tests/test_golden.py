"""Golden test: the planners' proposals on the demo's sample vault, compared with a committed recording.

Why: the planners are heuristics (tags, links, moves, frontmatter). A change that quietly alters what they propose passes unit tests
that only check one case at a time. This test fails on ANY difference in which proposals appear or in their action, confidence,
reason and evidence numbers. When the change is intended, re-record and commit the result so the diff is reviewed in the PR:

    pytest tests/test_golden.py --update-goldens

No Temporal, network or model: planners run directly on the sample vault (no embedding index, so only link, tag and folder evidence)."""
import json
from pathlib import Path
import pytest
from gardener import demo
from gardener.models import DriftConfig
from gardener.frontmatter import plan_frontmatter
from gardener.planner import parse_never_move, parse_rules, plan_reorg, validate
from gardener.tagging import plan_tags
from gardener.vault import scan_vault

GOLDEN = Path(__file__).parent / "goldens" / "sample_vault.json"


def _cfg() -> DriftConfig:   # the same settings `gardener demo` writes to its throwaway home
    return DriftConfig(no_llm_folders=["Private"], frontmatter_defaults={"status": "current"})


def record(vault: Path) -> dict:
    cfg = _cfg()
    notes = scan_vault(str(vault), cfg.ignore_dirs)
    rules = (vault / "Folder Rules.md").read_text(encoding="utf-8")
    allowed = parse_rules(rules)
    reorg = [p for p in plan_reorg(notes, cfg, allowed, never_move=parse_never_move(rules), skip_paths=("Folder Rules.md",)) if validate(p, allowed)]
    out = {}
    for job, props in (("frontmatter", plan_frontmatter(notes, cfg)), ("tags", plan_tags(notes, cfg)), ("reorg", reorg)):
        out[job] = [{"id": p.id, "action": p.action, "target": p.target, "confidence": round(p.confidence, 3), "reason": p.reason,
                     "payload": p.payload, "evidence": p.evidence}
                    for p in sorted(props, key=lambda p: p.id)]
    return json.loads(json.dumps(out, sort_keys=True))   # normalise tuples and key order


def test_planners_match_the_recorded_sample_vault_proposals(tmp_path, request):
    demo.build_sample(tmp_path)
    got = record(tmp_path)
    if request.config.getoption("--update-goldens"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        pytest.skip("golden re-recorded: review `git diff tests/goldens` and commit it")
    want = json.loads(GOLDEN.read_text())
    for job in sorted(set(want) | set(got)):
        w, g = {p["id"]: p for p in want.get(job, [])}, {p["id"]: p for p in got.get(job, [])}
        assert sorted(g) == sorted(w), f"{job}: proposals appeared or vanished: +{sorted(set(g) - set(w))} -{sorted(set(w) - set(g))}"
        for pid in w:
            assert g[pid] == w[pid], f"{job} {pid} changed:\n  recorded: {w[pid]}\n  now:      {g[pid]}"


def test_golden_never_proposes_anything_in_the_private_folder():
    for job, props in json.loads(GOLDEN.read_text()).items():
        assert props, f"{job} recorded no proposals: the sample vault should exercise every job"
        assert not [p for p in props if "Private/" in p["id"] or "Private/" in p["target"] or "Private/" in json.dumps(p["payload"])], job
