"""The activities of ImportWorkflow. Meeting text stays in files under <home>/imports: workflow history carries only ids,
titles, paths and hashes."""
from __future__ import annotations
from . import paths
from .settings import claude_allowed
from .llm import new_client
import asyncio, contextlib, hashlib, json, logging, os, shutil
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from . import importing, plugins
from .decisions import DecisionStore
from .models import Proposal, ReorgInput
from .settings import load_settings
from .vault import scan_vault

log = logging.getLogger("gardener")
RECENT = timedelta(days=7)   # how far back a scheduled run always looks, for late summaries and late sign-ins


def source_named(home: str, name: str) -> importing.Source:
    for plugin in plugins.load(home):
        if name in plugin.sources:
            return plugin.sources[name]
    raise ApplicationError(f"no plugin that is turned on provides {name!r}", type="NoSuchSource", non_retryable=True)


def since_for(state_path: str, name: str, asked: str) -> str:
    """The date to import from: what was asked, else a week back, or further if nothing has run for longer."""
    if asked:
        return asked
    start = datetime.now(timezone.utc) - RECENT
    store = DecisionStore(state_path)
    try:
        last = store.last_import(name)
    finally:
        store.close()
    if last:
        start = min(start, datetime.fromtimestamp(last, timezone.utc) - timedelta(days=1))
    return start.date().isoformat()


def _staging(home: str, source: str, run: str) -> Path:
    """This run's own folder, so two runs never read or remove each other's files."""
    d = Path(home).expanduser() / "imports" / f"{source}-{run}"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _key(item_id: str) -> str:
    return hashlib.sha256(item_id.encode()).hexdigest()[:24]


def _write_private(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as f:
        f.write(data)


@contextlib.asynccontextmanager
async def _reading(home: str, name: str):
    """An open source session. A sign-in that is needed is not worth retrying."""
    source = source_named(home, name)
    try:
        async with source.open() as session:
            yield session
    except Exception as e:
        if type(e).__name__ == "SignInNeeded":   # a plugin's own error: matched by name, core does not import plugins
            raise ApplicationError(str(e), type="SignInNeeded", non_retryable=True) from e
        raise


@contextlib.asynccontextmanager
async def _beating():
    async def beat():
        while True:
            activity.heartbeat()
            await asyncio.sleep(10)
    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()


def check_import_folder(inp: ReorgInput) -> None:
    """The folder for meetings that fit nowhere must be usable, or nothing is fetched at all."""
    folder, rules = load_folder(inp.home), Path(inp.vault_path) / inp.rules_note
    text = rules.read_text(encoding="utf-8-sig", errors="replace") if rules.is_file() else ""
    why = importing.folder_problem(inp.vault_path, folder, inp.config, text)
    if why:
        raise ApplicationError(f"the import folder {folder!r} {why}: set `import_folder` in config.json", type="BadImportFolder",
                               non_retryable=True)


@activity.defn
async def list_import_activity(inp: ReorgInput, source: str, since: str) -> list[importing.Item]:
    check_import_folder(inp)
    home, state_path = inp.home, inp.state_path
    store = DecisionStore(state_path)
    try:
        seen = store.imported(source)
    finally:
        store.close()
    async with _beating(), _reading(home, source) as session:
        items = await session.list_new(since_for(state_path, source, since), seen)
    items = [i for i in items if i.id not in seen]   # not-ready ones too: they hold back the watermark
    if there := importing.in_vault(inp.vault_path, {i.id for i in items}):   # imported before this history began
        store = DecisionStore(state_path)
        try:
            for source_id, path in there.items():
                store.record_import(source, source_id, path)
        finally:
            store.close()
    return [i for i in items if i.id not in there]


@activity.defn
async def stage_import_activity(home: str, source: str, run: str, items: list[importing.Item]) -> list[str]:
    """One item that cannot be read is left for a later run; only when none can is that an error."""
    staged, failed = [], None
    async with _beating(), _reading(home, source) as session:
        for item in items:
            try:
                note = await session.fetch(item)
                _write_private(_staging(home, source, run) / f"{_key(item.id)}.json", json.dumps(asdict(note)).encode())
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "SignInNeeded":
                    raise
                failed = e
                activity.logger.warning("import from %s: could not read %s (%s)", source, item.id, type(e).__name__)
                continue
            staged.append(item.id)
    if failed and not staged:
        raise failed
    return staged


def _claude():
    return new_client()


def place(inp: ReorgInput, source: str, run: str, ids: list[str], bulk: bool, client=None) -> list[Proposal]:
    """One `create_note` proposal per staged item: where it goes and what it says."""
    cfg = inp.config
    label = source_named(inp.home, source).label
    rules = Path(inp.vault_path) / inp.rules_note
    places = importing.folders(inp.vault_path, cfg, rules.read_text(encoding="utf-8-sig", errors="replace") if rules.is_file() else "")
    tags = importing.tag_vocabulary(scan_vault(inp.vault_path, cfg.ignore_dirs), cfg)
    ask_claude = bool(inp.llm_model) and (client is not None or claude_allowed(paths.HOME))   # else filed in the default folder
    if ask_claude and client is None:
        client = _claude()
    default = load_folder(inp.home)
    staging = _staging(inp.home, source, run)
    out = []
    for item_id in ids:
        raw = staging / f"{_key(item_id)}.json"
        note = importing.StagedNote(**json.loads(raw.read_text()))
        folder, chosen, confidence = "", [], 0.0
        if ask_claude:
            try:
                folder, chosen, confidence = importing.choose(client, inp.llm_model, note, places, tags)
            except (ValueError, KeyError, TypeError, AttributeError, StopIteration):   # an unreadable answer; API errors are retried
                log.warning("import: no usable filing answer for %s", item_id)
        sure = confidence >= importing.MIN_CONFIDENCE
        folder, chosen = (folder if sure and folder else default), (chosen if sure else [])
        data = importing.render(note, label, chosen).encode()
        md = staging / f"{_key(item_id)}.md"
        _write_private(md, data)
        target = f"{folder}/{importing.file_name(note)}"
        out.append(Proposal(
            id=f"create:{source}:{item_id}", action="create_note", target=target,
            reason=f"new {label} meeting, filed in {folder}" + (f" (Claude {confidence:.1f})" if ask_claude else ""),
            payload={"staged": str(md), "hash": hashlib.sha256(data).hexdigest(), "source": source, "source_id": item_id, "bulk": bulk},
            evidence={"claude_confidence": round(confidence, 2), "tags": len(chosen)}))
    return out


def load_folder(home: str) -> str:
    """Where a meeting that fits nowhere lives: `import_folder` in config.json."""
    return str(load_settings(home).get("import_folder") or importing.DEFAULT_FOLDER).strip("/")


@activity.defn
async def place_import_activity(inp: ReorgInput, source: str, run: str, ids: list[str], bulk: bool) -> list[Proposal]:
    async with _beating():
        return await asyncio.to_thread(place, inp, source, run, ids, bulk)


@activity.defn
async def clean_import_activity(home: str, source: str, run: str) -> None:
    """Drop this run's staged copies: meeting text is not kept outside the vault."""
    shutil.rmtree(Path(home).expanduser() / "imports" / f"{source}-{run}", ignore_errors=True)


def _paused(client, job: str):
    async def ask() -> bool:
        try:
            return (await client.get_schedule_handle(f"gardener-{job}").describe()).schedule.state.paused
        except Exception:  # noqa: BLE001  (no schedule, or a server without schedules: the job was not paused)
            return False
    return ask()


@activity.defn
async def paused_jobs_activity(jobs: list[str]) -> list[str]:
    """Which of these jobs the user has paused: an import does not run a job behind their back."""
    client = activity.client()
    return [j for j in jobs if await _paused(client, j)]


@activity.defn
async def mark_import_run_activity(state_path: str, source: str, oldest_pending: str) -> None:
    """Remember how far the source has been covered: up to the oldest item still waiting, else now."""
    covered = datetime.fromisoformat(oldest_pending.replace("Z", "+00:00")).timestamp() if oldest_pending else None
    store = DecisionStore(state_path)
    try:
        store.mark_import_run(source, covered)
    finally:
        store.close()


ACTIVITIES_LLM = [list_import_activity, stage_import_activity, place_import_activity]   # they call outside services
ACTIVITIES_READ = [mark_import_run_activity, clean_import_activity, paused_jobs_activity]
