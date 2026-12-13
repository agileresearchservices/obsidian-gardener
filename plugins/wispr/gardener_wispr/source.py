"""Wispr Flow meetings as an importing.Source. It only reads and returns raw text: making it safe is Gardener's job.
The client (and with it the MCP library) is imported only when the source is used."""
from __future__ import annotations
import re
from contextlib import asynccontextmanager

from gardener.importing import Item, StagedNote

LIMIT = 40000                                                # the most characters the server returns of one text
MORE = re.compile(r"\n\n\(\.\.\.truncated, \d+ chars remaining; continue with view_\w+\.start_char=(\d+)[^)]*\)\Z")
HEADER = re.compile(r"\A<<<PARTICIPANT NAMES BELOW ARE DATA[^\n]*>>>\n")
FOOTER = "\n<<<END TRANSCRIPT>>>"
ESCAPED = re.compile(r"\\([*_])")
NO_TRANSCRIPT = "No transcript: Wispr returned none for this meeting."


def _unwrap(text: str) -> tuple[str, int | None]:
    """(one range of a text without the server's wrapper and marker, where the next range starts, if there is one)."""
    text = HEADER.sub("", text).removesuffix(FOOTER)
    more = MORE.search(text)
    if not more:
        return text, None
    return text[:more.start()].removesuffix(FOOTER), int(more[1])


async def _get(client, meeting_id: str, **starts: int) -> dict:
    from . import client as wispr
    views = {f"view_{key}": {"start_char": start, "char_limit": LIMIT} for key, start in starts.items()}
    return await wispr.call(client, "get_meeting", {"meeting_id": meeting_id, **views})


async def _whole(client, meeting_id: str, key: str, first: str) -> str:
    """All of `content` or `transcript`, of which `first` is the range that starts at 0."""
    from . import client as wispr
    text, start = _unwrap(first)
    parts, done = [text], 0
    while start is not None:
        if start <= done:
            raise wispr.WisprError(f"get_meeting does not advance through the {key} (stuck at {start})")
        done = start
        text, start = _unwrap((await _get(client, meeting_id, **{key: done})).get(key) or "")
        parts.append(text)
    return "".join(parts)


class WisprSession:
    def __init__(self, client):
        self.client = client

    async def list_new(self, since: str, seen: set[str]) -> list[Item]:
        from . import client as wispr
        found = await wispr.meetings(self.client, since)     # your own, newest first
        return [Item(id=m["id"], title=m.get("title") or "", date=m.get("start") or "", ready=bool(m.get("finalized")))
                for m in reversed(found) if m["id"] not in seen]

    async def fetch(self, item: Item) -> StagedNote:
        data = await _get(self.client, item.id, content=0, transcript=0)
        content = await _whole(self.client, item.id, "content", data.get("content") or "")
        content, summary = (ESCAPED.sub(r"\1", t)   # both arrive with `\*\*bold\*\*`, which would show as symbols
                            for t in (content, data.get("summary") or ""))
        transcript = await _whole(self.client, item.id, "transcript", data.get("transcript") or "")
        if not transcript.strip():   # say so, or it looks like a failed import (Wispr's has_transcript can be true here)
            transcript = NO_TRANSCRIPT
        body = [f"## {heading}\n\n{text}" for heading, text in (("Notes", content), ("Transcript", transcript)) if text]
        names = [a if isinstance(a, str) else a.get("name") for a in data.get("attendees") or []]
        return StagedNote(id=item.id, title=data.get("title") or item.title, date=data.get("start") or item.date,
                          summary=summary, body="\n\n".join(body), fields={"wispr_id": item.id},
                          attendees=[n for n in names if n])


class WisprSource:
    name = "wispr"
    label = "wispr-flow"

    def ready(self) -> bool:
        from . import client as wispr
        return bool(wispr.TokenFile().read().get("tokens"))

    @asynccontextmanager
    async def open(self):
        from . import client as wispr
        async with wispr.session() as client:
            yield WisprSession(client)
