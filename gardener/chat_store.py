"""Where a conversation lives on disk: `<home>/chat/<id>.jsonl` (one message per line, the transcript the model is sent) and
`<home>/chat/<id>.proposals/<approval>.json` (a staged change and its diff, for the page to show). Plain files, owner only: note text the
model read stays here and never enters Temporal's history. Only activities write them."""
from __future__ import annotations
import json, os, re, time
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


def append(home: str | Path, convo: str, message: dict) -> None:
    f = _file(home, convo)
    fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as out:
        out.write(json.dumps({**message, "t": round(time.time(), 1)}, ensure_ascii=False) + "\n")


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


def for_model(messages: list[dict]) -> list[dict]:
    """What the Messages API is sent: role and content only."""
    return [{"role": m["role"], "content": m["content"]} for m in messages]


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
