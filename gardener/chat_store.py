"""Where a conversation lives on disk: `<home>/chat/<id>.jsonl` (one message per line, the transcript the model is sent) and
`<home>/chat/<id>.proposals/<approval>.json` (a staged change and its diff, for the page to show). Plain files, owner only: note text the
model read stays here and never enters Temporal's history. Only activities write them."""
from __future__ import annotations
import json, os, re, shutil, time
from pathlib import Path

ID = re.compile(r"^chat-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
APPROVAL = re.compile(r"^[0-9a-f]{12}$")


def chat_dir(home: str | Path) -> Path:
    d = Path(home).expanduser() / "chat"
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    return d


def _file(home: str | Path, convo: str) -> Path:
    if not ID.match(convo):
        raise ValueError("not a conversation id")
    return chat_dir(home) / f"{convo}.jsonl"


def append(home: str | Path, convo: str, message: dict, key: str = "") -> bool:
    """Add one message. With a `key` the message is added once: an activity that is retried finds its message already there. Returns whether it was added."""
    f = _file(home, convo)
    if key:
        message = {**message, "key": key}
        if any(m.get("key") == key for m in load(home, convo)):
            return False
    fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as out:
        out.write(json.dumps({**message, "t": round(time.time(), 1)}, ensure_ascii=False) + "\n")
    return True


def find(home: str | Path, convo: str, key: str) -> dict | None:
    return next((m for m in load(home, convo) if m.get("key") == key), None)


def tokens_used(home: str | Path, convo: str) -> int:
    """Tokens the model calls of this conversation have used, so the budget holds when the workflow restarts."""
    return sum(int(m.get("tokens", 0) or 0) for m in load(home, convo))


def load(home: str | Path, convo: str) -> list[dict]:
    f = _file(home, convo)
    if not f.is_file():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue   # a half-written last line: the next append starts a new one
    return out


OLD_RESULT_CHARS = 800
KEEP_RESULTS = 2          # the latest tool-result messages are sent whole; older ones are shortened


def _result_ids(m: dict) -> list[str]:
    return [b["id"] for b in m["content"] if isinstance(m.get("content"), list) and b.get("type") == "tool_use"] if m["role"] == "assistant" else []


def for_model(messages: list[dict]) -> list[dict]:
    """What the Messages API is sent: role and content only. Every tool request is answered (a request whose tool never ran, or whose
    answer was lost, gets an error result: otherwise the API refuses the whole conversation from then on), and old tool results are shortened."""
    out: list[dict] = []
    for i, m in enumerate(messages):
        out.append({"role": m["role"], "content": m["content"]})
        wanted = _result_ids(m)
        if not wanted:
            continue
        nxt = messages[i + 1] if i + 1 < len(messages) else None
        answered = {b.get("tool_use_id") for b in nxt["content"] if nxt and nxt["role"] == "user" and isinstance(nxt["content"], list)} if nxt else set()
        missing = [w for w in wanted if w not in answered]
        if missing and (nxt is None or nxt["role"] != "user" or not isinstance(nxt["content"], list)):
            out.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": w, "content": "This tool did not run.", "is_error": True} for w in missing]})
    holders = [i for i, m in enumerate(out) if m["role"] == "user" and isinstance(m["content"], list)]
    for i in holders[:-KEEP_RESULTS]:
        out[i] = {"role": "user", "content": [{**b, "content": (b["content"][:OLD_RESULT_CHARS] + " [older result shortened]") if isinstance(b.get("content"), str)
                                               and len(b["content"]) > OLD_RESULT_CHARS else b.get("content")} if b.get("type") == "tool_result" else b
                                              for b in out[i]["content"]]}
    return out


def save_proposal(home: str | Path, convo: str, approval: str, data: dict) -> None:
    if not APPROVAL.match(approval):
        raise ValueError("not an approval id")
    d = _file(home, convo).with_suffix(".proposals")
    d.mkdir(exist_ok=True)
    d.chmod(0o700)
    f = d / f"{approval}.json"
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False)


def load_proposal(home: str | Path, convo: str, approval: str) -> dict | None:
    if not APPROVAL.match(approval):
        return None
    f = _file(home, convo).with_suffix(".proposals") / f"{approval}.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def conversations(home: str | Path, limit: int = 50) -> list[dict]:
    """Newest first: id, a title (the first thing the person said) and when it last changed."""
    out = []
    for f in chat_dir(home).glob("chat-*.jsonl"):
        if not ID.match(f.stem):
            continue
        title = ""
        for m in load(home, f.stem):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                title = " ".join(m["content"].split())[:80]
                break
        out.append({"id": f.stem, "title": title or "(empty)", "updated": f.stat().st_mtime})
    return sorted(out, key=lambda c: -c["updated"])[:limit]


def prune(home: str | Path, days: int = 90, apply: bool = False, now: float | None = None) -> list[str]:
    """Conversations not touched for `days` days: their transcript and staged diffs. Returns their ids; deletes them only with `apply`
    (the default shows what would go). Nothing here touches the vault; a conversation's workflow, if still alive, ends by itself when idle."""
    cutoff = (time.time() if now is None else now) - days * 86400
    gone = []
    for f in chat_dir(home).glob("chat-*.jsonl"):
        if not ID.match(f.stem) or f.stat().st_mtime > cutoff:
            continue
        gone.append(f.stem)
        if apply:
            shutil.rmtree(f.with_suffix(".proposals"), ignore_errors=True)
            f.unlink(missing_ok=True)
    return sorted(gone)
