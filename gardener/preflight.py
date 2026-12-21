"""Pre-flight: confirm every service a run needs is actually up BEFORE starting it.

    python -m gardener.preflight --vault ~/Vault --sqlite-path ~/.gardener/index.db --llm --write

Exit code 0 when nothing failed (warnings allowed), 1 otherwise. Each check returns (level, message) with level
ok | warn | fail; checks never raise and never send vault content anywhere (the Anthropic check only retrieves model
metadata, which is free)."""
from __future__ import annotations
import argparse, asyncio, json, os, shutil, sqlite3, subprocess, sys, urllib.parse, urllib.request
from dataclasses import dataclass
from pathlib import Path
from .llm import DEFAULT_MODEL
from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE
from .paths import anthropic_auth, home, vault_arg, temporal_address

from .paths import HOME
from .settings import load_settings
from . import plugins

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    level: str
    detail: str


def check_vault(vault: str) -> Check:
    p = Path(vault).expanduser()
    if not p.is_dir():
        return Check("vault", FAIL, f"{p} is not a directory")
    n = sum(1 for _ in p.rglob("*.md"))
    return Check("vault", OK if n else WARN, f"{n} markdown notes" if n else "no markdown notes found")


def check_index(vault: str, sqlite_path: str, skip: tuple[str, ...] = (".obsidian", ".git", ".trash")) -> Check:
    """Does the search index list the notes that are in the vault? Compares file paths only (nothing is read or sent anywhere).
    An index that is behind, or still lists notes that were moved or deleted, makes search answer from the past."""
    if not sqlite_path or not Path(sqlite_path).expanduser().is_file():
        return Check("search index", WARN, "not built yet: it is made by the first run (`gardener run reorg --preview`)")
    root = Path(vault).expanduser()
    try:
        with sqlite3.connect(f"file:{Path(sqlite_path).expanduser()}?mode=ro", uri=True, timeout=5) as db:
            indexed = {r[0] for r in db.execute("select path from notes")}
    except sqlite3.Error as e:
        return Check("search index", WARN, f"could not be read ({e})")
    on_disk = {p.relative_to(root).as_posix() for p in root.rglob("*.md") if not any(part in skip for part in p.relative_to(root).parts[:-1])}
    missing, stale = on_disk - indexed, indexed - on_disk
    if not missing and not stale:
        return Check("search index", OK, f"{len(indexed)} notes, matches the vault")
    parts = ([f"{len(missing)} in the vault but not indexed"] if missing else []) + ([f"{len(stale)} indexed but no longer in the vault"] if stale else [])
    return Check("search index", WARN, f"{', '.join(parts)}: the next run brings it up to date (`gardener run reorg --preview` now)")


def check_outside_vault(vault: str, **paths: str) -> list[Check]:
    """State, index and cache files must be writable and must not live inside the vault (a synced vault would copy them around)."""
    out, root = [], Path(vault).expanduser().resolve()
    for name, raw in paths.items():
        if not raw:
            out.append(Check(name, FAIL, "not configured"))
            continue
        p = Path(raw).expanduser().resolve()
        if p == root or root in p.parents:
            out.append(Check(name, FAIL, f"{p} is inside the vault; keep Gardener's files outside it"))
            continue
        d = p.parent
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".gardener-probe-{os.getpid()}"
            probe.write_text("x")
            probe.unlink()
            out.append(Check(name, OK, str(p)))
        except OSError as e:
            out.append(Check(name, FAIL, f"{d} not writable ({e})"))
    return out


def check_git() -> Check:
    if not shutil.which("git"):
        return Check("git", FAIL, "git not found (snapshots need it)")
    v = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    return Check("git", OK, v)


def check_config(conf: dict) -> list[Check]:
    from .settings import REMOVED_KEYS
    old = [k for k in REMOVED_KEYS if conf.get(k)]
    return [Check("config", WARN, f"no longer used, remove from config.json: {', '.join(old)}")] if old else []


def check_plugins(home: str) -> list[Check]:
    loaded, problems = plugins.load_report(home)
    checks = [Check(f"plugin:{n}", FAIL, why) for n, why in problems.items()]
    for p in loaded:
        try:
            checks += p.checks(home) if p.checks else [Check(f"plugin:{p.name}", OK, "loaded")]
        except Exception as e:
            checks.append(Check(f"plugin:{p.name}", FAIL, f"its check failed ({type(e).__name__}: {e})"))
    return checks


def check_services() -> list[Check]:
    """Installed background services that cannot run (macOS launchd, Linux systemd)."""
    from . import service
    if not service.supported():
        return []
    return [Check(f"service:{n}", FAIL, why) for n, why in service.problems().items()]


def check_temporal_cli() -> Check:
    if shutil.which("temporal"):
        return Check("temporal-cli", OK, "installed")
    return Check("temporal-cli", WARN, "Temporal CLI not found (`gardener up` needs it): https://docs.temporal.io/cli")


def check_sqlite_vec() -> Check:
    try:
        import sqlite3, sqlite_vec
        db = sqlite3.connect(":memory:")
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        return Check("sqlite-vec", OK, "extension loads")
    except Exception as e:
        return Check("sqlite-vec", WARN, f"cannot load ({str(e)[:60]}); fine: search is keyword-only. For semantic search use a Python that allows SQLite extensions (python.org or uv builds do)")


def check_ollama(url: str, model: str, get=None) -> Check:
    get = get or (lambda u: json.load(urllib.request.urlopen(u, timeout=3)))
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host not in ("localhost", "::1") and not host.startswith("127."):
        return Check("ollama", WARN, f"{host} is not this machine: the text of every note is sent to it for indexing")
    try:
        names = [m["name"] for m in get(url.rstrip("/") + "/api/tags")["models"]]
    except Exception:
        return Check("ollama", FAIL, f"not reachable at {url}; it is required: run `gardener setup`, or `ollama serve`")
    if not any(n == model or n.split(":")[0] == model for n in names):
        return Check("ollama", FAIL, f"up, but model {model!r} is not pulled: `ollama pull {model}`")
    return Check("ollama", OK, f"up at {url}, {model} available")


def check_anthropic(model: str, client=None) -> Check:
    try:
        if client is None:
            import anthropic
            client = anthropic.Anthropic(timeout=10, **anthropic_auth())
        client.models.retrieve(model)  # metadata only: free, sends no vault content
        return Check("anthropic", OK, f"authenticated, {model} available")
    except Exception as e:
        return Check("anthropic", FAIL, f"{type(e).__name__}: {str(e)[:120]}; try `ant auth login`, or put an API key in {home() / 'anthropic_api_key'}")


async def check_temporal(address: str, queues: list[str], namespace: str = "default", client=None) -> list[Check]:
    from temporalio.api.enums.v1 import TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
    try:
        if client is None:
            from temporalio.client import Client
            client = await asyncio.wait_for(Client.connect(address), 8)
    except Exception as e:
        return [Check("temporal", FAIL, f"server not reachable at {address} ({type(e).__name__}); start it with `gardener up`")]
    out = [Check("temporal", OK, f"server up at {address}")]
    for q in queues:
        try:
            r = await client.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
                namespace=namespace, task_queue=TaskQueue(name=q), task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY))
            w = await client.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
                namespace=namespace, task_queue=TaskQueue(name=q), task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW))
            n = len(r.pollers) + len(w.pollers)
            out.append(Check(f"worker:{q}", OK if n else FAIL, f"{n} pollers" if n else f"no worker polling {q}; start it with `gardener up`"))
        except Exception as e:
            out.append(Check(f"worker:{q}", FAIL, f"cannot inspect queue ({e})"))
    return out


def check_update() -> list[Check]:
    """For `gardener doctor`: whether there is a newer release. Not being able to look is not a problem."""
    if os.environ.get("GARDENER_NO_UPDATE_CHECK"):
        return []
    from . import upgrade
    from .cli import version
    newest = upgrade.latest_release(timeout=5)
    if newest is None:
        return [Check("version", OK, f"{version()} (could not look for a newer one)")]
    if newest > upgrade.number(version()):
        return [Check("version", WARN, f"{upgrade.text(newest)} is available, you have {version()}: run `gardener upgrade`")]
    return [Check("version", OK, f"{version()}, the newest release")]


async def run(vault: str, sqlite_path: str = "", ollama_url: str = "http://localhost:11434",
              embed_model: str = "nomic-embed-text", llm: bool = False, llm_model: str = DEFAULT_MODEL,
              write: bool = False, state_path: str = "", cache_path: str = "", git_dir: str = "",
              address: str = "", temporal: bool = True) -> list[Check]:
    checks = [check_vault(vault), check_git(), check_temporal_cli()]
    paths = {k: v for k, v in {"state": state_path, "llm-cache": cache_path, "snapshots": git_dir}.items() if v}
    paths["index"] = sqlite_path
    checks += [check_sqlite_vec(), check_ollama(ollama_url, embed_model)]
    checks += check_outside_vault(vault, **paths)
    checks.append(check_index(vault, sqlite_path))
    if llm:
        checks.append(check_anthropic(llm_model))
    if temporal:
        queues = [SLOW_QUEUE] + ([LLM_QUEUE] if llm else []) + ([WRITE_QUEUE] if write else [])
        checks += await check_temporal(address or temporal_address(), queues)
    return checks


def render(checks: list[Check]) -> str:
    mark = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}
    return "\n".join(f"[{mark[c.level]}] {c.name:<18} {c.detail}" for c in checks)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    vault_arg(ap)
    ap.add_argument("--sqlite-path", default="")
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--embed-model", default="nomic-embed-text")
    ap.add_argument("--llm", action="store_true", help="the run uses Claude (checks credentials and the llm worker)")
    ap.add_argument("--llm-model", default=DEFAULT_MODEL)
    ap.add_argument("--write", action="store_true", help="the run applies changes (checks the write worker and snapshot dir)")
    ap.add_argument("--state-path", default="")
    ap.add_argument("--cache-path", default="")
    ap.add_argument("--git-dir", default="")
    ap.add_argument("--no-temporal", action="store_true")
    a = ap.parse_args(argv)
    checks = asyncio.run(run(a.vault, a.sqlite_path, a.ollama_url, a.embed_model, a.llm, a.llm_model, a.write,
                             a.state_path, a.cache_path, a.git_dir, temporal=not a.no_temporal))
    checks += check_config(load_settings(HOME))
    checks += check_plugins(HOME)
    checks += check_services()
    checks += check_update()
    print(render(checks))
    bad = [c for c in checks if c.level == FAIL]
    print(f"\n{'NOT READY: ' + str(len(bad)) + ' check(s) failed' if bad else 'ready'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
