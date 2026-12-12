"""Pre-flight: confirm every service a run needs is actually up BEFORE starting it.

    python -m gardener.preflight --vault ~/Vault --sqlite-path ~/.gardener/index.db --llm --write

Exit code 0 when nothing failed (warnings allowed), 1 otherwise. Each check returns (level, message) with level
ok | warn | fail; checks never raise and never send vault content anywhere (the Anthropic check only retrieves model
metadata, which is free)."""
from __future__ import annotations
import argparse, asyncio, json, os, shutil, stat, subprocess, sys, urllib.parse, urllib.request
from dataclasses import dataclass
from pathlib import Path
from .llm import DEFAULT_MODEL
from .workflows import LLM_QUEUE, SLOW_QUEUE, WRITE_QUEUE
from .paths import vault_arg

from .paths import HOME
from .privacy import unmatched
from .settings import load_settings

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


def check_private(vault: str, entries: list[str]) -> Check:
    bad = unmatched(vault, entries)
    if bad:
        return Check("private-folders", FAIL, f"{bad} match nothing in the vault, so they protect nothing; fix no_llm_folders in config.json")
    return Check("private-folders", OK, f"{len(entries)} found in the vault")


def check_git() -> Check:
    if not shutil.which("git"):
        return Check("git", FAIL, "git not found (snapshots need it)")
    v = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    return Check("git", OK, v)


def check_config(conf: dict) -> list[Check]:
    from .settings import REMOVED_KEYS
    old = [k for k in REMOVED_KEYS if conf.get(k)]
    return [Check("config", WARN, f"no longer used, remove from config.json: {', '.join(old)}")] if old else []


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
        return Check("ollama", WARN, f"{host} is not this machine: the text of every note, private folders included, is sent to it for indexing")
    try:
        names = [m["name"] for m in get(url.rstrip("/") + "/api/tags")["models"]]
    except Exception:
        return Check("ollama", WARN, f"not reachable at {url}; fine: search is keyword-only and similar-note evidence is off. For semantic search run `ollama serve`")
    if not any(n == model or n.split(":")[0] == model for n in names):
        return Check("ollama", WARN, f"up, but model {model!r} is not pulled (keyword-only search until you run `ollama pull {model}`)")
    return Check("ollama", OK, f"up at {url}, {model} available")


def check_slack(env: dict[str, str] | None = None, client_factory=None) -> list[Check]:
    """Slack env vars present, bot token valid (auth.test is free), app-level token valid (Socket Mode)."""
    from .slack_notify import ENV_FILE, slack_env
    token_file = Path(ENV_FILE).expanduser()
    exposed = token_file.is_file() and stat.S_IMODE(token_file.stat().st_mode) & 0o077
    env = env if env is not None else slack_env()
    need = [k for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USER") if not env.get(k)]
    if need:
        return [Check("slack", FAIL, f"missing {', '.join(need)}; put them in ~/.gardener/slack.env")]
    out = []
    try:
        if client_factory is None:
            from slack_sdk import WebClient
            client_factory = lambda tok: WebClient(token=tok)
        r = client_factory(env["SLACK_BOT_TOKEN"]).auth_test()
        out.append(Check("slack-bot", OK, f"authenticated as {r.get('user', '?')} in {r.get('team', '?')}"))
    except Exception as e:
        out.append(Check("slack-bot", FAIL, f"bot token rejected ({type(e).__name__}: {str(e)[:80]})"))
    try:
        client_factory(env["SLACK_BOT_TOKEN"]).apps_connections_open(app_token=env["SLACK_APP_TOKEN"])
        out.append(Check("slack-socket", OK, "app-level token accepted (Socket Mode)"))
    except Exception as e:
        out.append(Check("slack-socket", FAIL, f"app token rejected; enable Socket Mode with connections:write ({type(e).__name__})"))
    if exposed:
        out.append(Check("slack-env-mode", WARN, f"other accounts can read the Slack tokens: chmod 600 {token_file}"))
    return out


def check_anthropic(model: str, client=None) -> Check:
    try:
        if client is None:
            import anthropic
            client = anthropic.Anthropic(timeout=10)
        client.models.retrieve(model)  # metadata only: free, sends no vault content
        return Check("anthropic", OK, f"authenticated, {model} available")
    except Exception as e:
        return Check("anthropic", FAIL, f"{type(e).__name__}: {str(e)[:120]}; try `ant auth login`")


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


async def run(vault: str, sqlite_path: str = "", ollama_url: str = "http://localhost:11434",
              embed_model: str = "nomic-embed-text", llm: bool = False, llm_model: str = DEFAULT_MODEL,
              write: bool = False, state_path: str = "", cache_path: str = "", git_dir: str = "",
              address: str = "", temporal: bool = True, slack: bool = False, private: list[str] | None = None) -> list[Check]:
    checks = [check_vault(vault), check_git(), check_temporal_cli()]
    if private:
        checks.append(check_private(vault, private))
    paths = {k: v for k, v in {"state": state_path, "llm-cache": cache_path, "snapshots": git_dir}.items() if v}
    paths["index"] = sqlite_path
    checks += [check_sqlite_vec(), check_ollama(ollama_url, embed_model)]
    checks += check_outside_vault(vault, **paths)
    if llm:
        checks.append(check_anthropic(llm_model))
    if slack:
        checks += check_slack()
    if temporal:
        queues = [SLOW_QUEUE] + ([LLM_QUEUE] if llm else []) + ([WRITE_QUEUE] if write else [])
        checks += await check_temporal(address or os.getenv("TEMPORAL_ADDRESS", "localhost:7233"), queues)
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
    ap.add_argument("--slack", action="store_true", help="the run posts to Slack (checks tokens)")
    ap.add_argument("--no-temporal", action="store_true")
    a = ap.parse_args(argv)
    checks = asyncio.run(run(a.vault, a.sqlite_path, a.ollama_url, a.embed_model, a.llm, a.llm_model, a.write,
                             a.state_path, a.cache_path, a.git_dir, temporal=not a.no_temporal, slack=a.slack,
                             private=load_settings(HOME).get("no_llm_folders", [])))
    checks += check_config(load_settings(HOME))
    print(render(checks))
    bad = [c for c in checks if c.level == FAIL]
    print(f"\n{'NOT READY: ' + str(len(bad)) + ' check(s) failed' if bad else 'ready'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
