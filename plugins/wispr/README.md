# gardener-wispr

An optional Obsidian Gardener plugin that imports your Wispr Flow meetings. Without it, Gardener is unchanged.

    pipx inject obsidian-gardener ./plugins/wispr    # 1. install
    gardener wispr login                             # 2. sign in: turns it on and schedules it

It only ever calls two Wispr tools, `search_meetings` and `get_meeting`, both read-only. Details, bulk import and how to turn it
off: [docs/plugins.md](../../docs/plugins.md).
