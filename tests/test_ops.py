import plistlib, subprocess
from datetime import timedelta
from pathlib import Path
from temporalio.client import ScheduleOverlapPolicy
from gardener import schedule, service, snapshot


def test_schedules_start_enabled_and_claude_ones_only_when_claude_works():
    on = lambda **kw: {n for n, sc in schedule.build_schedules("/v", "/h", **kw).items() if not sc.state.paused}
    assert on() == {"gardener-frontmatter", "gardener-reorg", "gardener-tags"}
    assert on(claude=True) == set(schedule.PLANS)
    assert on(claude=True, paused=True) == set()


def test_schedules_skip_overlap_and_only_llm_ones_use_the_api():
    s = schedule.build_schedules("/v", "/h")
    assert set(s) == {"gardener-propagate", "gardener-frontmatter", "gardener-links", "gardener-reorg", "gardener-tags"}
    for sc in s.values():
        assert sc.policy.overlap == ScheduleOverlapPolicy.SKIP
        assert sc.action.task_queue == "gardener-slow"
    llm = {n for n, sc in s.items() if sc.action.args[0].llm_model}
    assert llm == {"gardener-propagate", "gardener-links"}
    assert s["gardener-propagate"].spec.intervals[0].every == timedelta(minutes=30)
    assert all(sc.action.args[0].git_dir.endswith("snapshots.git") for sc in s.values())  # changes get a snapshot


def test_launchd_plists_round_trip_and_use_absolute_paths(tmp_path):
    sp = service.specs(tmp_path, Path("/repo"), python="/repo/.venv/bin/python", temporal="/bin/temporal", vault="/v")
    assert "watcher" not in service.specs(tmp_path, Path("/repo"))          # no vault given: no watcher guessed
    assert set(sp) == {"temporal", "worker", "ui", "watcher", "keepawake", "ollama"}
    assert sp["ui"]["ProgramArguments"][1:] == ["-m", "gardener.web", "--no-open"] and sp["ui"]["StandardOutPath"].endswith("logs/ui.log")
    assert sp["ollama"]["ProgramArguments"][-1] == "serve"
    for name, spec in sp.items():
        back = plistlib.loads(plistlib.dumps(spec))
        assert back["Label"] == f"com.gardener.{name}" and back["KeepAlive"] is True and back["RunAtLoad"] is True
        assert back["ProgramArguments"][0].startswith("/") and back["StandardOutPath"].startswith(str(tmp_path / "logs"))
    assert sp["worker"]["EnvironmentVariables"]["GARDENER_ROLE"] == "control"
    assert str(tmp_path / "temporal.db") in sp["temporal"]["ProgramArguments"]


def test_snapshot_falls_back_to_a_zip_when_git_fails(tmp_path, monkeypatch):
    v = tmp_path / "v"; v.mkdir(); (v / "a.md").write_text("hello")
    def boom(*a, **k): raise subprocess.CalledProcessError(1, "git")
    monkeypatch.setattr(snapshot, "snapshot", boom)
    out = snapshot.snapshot_or_zip(str(tmp_path / "s.git"), str(v), "before batch 1")
    assert out.startswith("zip:") and Path(out[4:]).exists() and "before_batch_1" in out
    import zipfile
    assert zipfile.ZipFile(out[4:]).read("a.md") == b"hello"


def test_snapshot_normal_path_still_returns_a_sha(tmp_path):
    v = tmp_path / "v"; v.mkdir(); (v / "a.md").write_text("x")
    assert len(snapshot.snapshot_or_zip(str(tmp_path / "s.git"), str(v), "l")) == 40


def test_reorg_without_a_rules_note_proposes_nothing_instead_of_failing(tmp_path):
    import asyncio
    from temporalio.testing import ActivityEnvironment
    from gardener.activities import plan_reorg_activity
    from gardener.models import DriftConfig
    (tmp_path / "Inbox").mkdir()
    (tmp_path / "Inbox" / "a.md").write_text("# a\n")
    out = asyncio.run(ActivityEnvironment().run(plan_reorg_activity, str(tmp_path), "Folder Rules.md", DriftConfig()))
    assert out == []


def test_rules_note_reaches_every_entry_point(tmp_path):
    from gardener.run import flags_to_input, make_parser
    assert flags_to_input(make_parser().parse_args(["reorg", "--vault", "/v", "--rules-note", "Rules.md"])).rules_note == "Rules.md"
    assert schedule.build_schedules("/v", "/h", rules_note="Rules.md")["gardener-reorg"].action.args[0].rules_note == "Rules.md"
    w = service.specs(tmp_path, Path("/repo"), vault="/v", rules_note="Rules.md")["watcher"]["ProgramArguments"]
    assert w[-2:] == ["--rules-note", "Rules.md"]


def test_every_activity_is_registered_on_a_worker():
    """A new activity that is not in worker.py's lists fails only in production ("not registered on this worker")."""
    from gardener import activities, worker
    defined = {f for f in vars(activities).values() if callable(f) and hasattr(f, "__temporal_activity_definition")}
    registered = set(worker.READ) | set(worker.LLM) | set(worker.WRITE)
    assert defined and defined <= registered, sorted(f.__name__ for f in defined - registered)


async def test_installing_schedules_removes_the_obsolete_ones(monkeypatch, capsys):
    from temporalio.service import RPCError, RPCStatusCode
    made, deleted = [], []

    class Handle:
        def __init__(self, name): self.name = name

        async def delete(self):
            if self.name == "gardener-review":
                raise RPCError("gone", RPCStatusCode.NOT_FOUND, b"")
            deleted.append(self.name)

    class Client:
        def get_schedule_handle(self, name): return Handle(name)
        async def create_schedule(self, name, sched): made.append(name)

    async def client(): return Client()
    monkeypatch.setattr(schedule, "_client", client)
    monkeypatch.setattr(schedule, "claude_works", lambda: False)   # never ask the real API from a test
    await schedule.install("/v", "/h")
    assert deleted == ["gardener-summary"] and sorted(made) == sorted(schedule.PLANS)
    assert "removed gardener-summary" in capsys.readouterr().out
