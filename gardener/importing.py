"""Bringing notes in from somewhere else (a plugin's `Source`). A source only reads and returns text: Gardener decides where the
note goes, makes the text inert and writes it through the same rule, snapshot and undo as every other change."""
from __future__ import annotations
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class Item:
    """Something a source has that could become a note."""
    id: str                      # stable in the source: an imported id is never imported again
    title: str
    date: str = ""               # ISO 8601, when it happened
    ready: bool = True           # False while the source may still change it


@dataclass
class StagedNote:
    """The raw text of one item. `summary` and `body` are Markdown from outside and are never trusted."""
    id: str
    title: str
    date: str = ""
    summary: str = ""
    body: str = ""               # everything after the summary, e.g. the transcript
    fields: dict = field(default_factory=dict)        # extra frontmatter: strings or lists of strings
    attendees: list[str] = field(default_factory=list)


class Session(Protocol):
    async def list_new(self, since: str, seen: set[str]) -> list[Item]:
        """Ready items from `since` (ISO date) whose id is not in `seen`, oldest first."""
        ...

    async def fetch(self, item: Item) -> StagedNote: ...


class Source(Protocol):
    name: str                                          # "wispr": the ledger key and `gardener import <name>`
    label: str                                         # written to frontmatter `source:`, e.g. "wispr-flow"

    def open(self) -> AbstractAsyncContextManager[Session]: ...
