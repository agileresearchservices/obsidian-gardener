# gardener-wispr

An optional Obsidian Gardener plugin that imports your Wispr Flow meetings. Without it, Gardener is unchanged.

    gardener setup           # choose it under Plugins: installs it and signs you in
    gardener wispr login     # sign in again later; signing in turns it on and schedules it

It only ever calls two Wispr tools, `search_meetings` and `get_meeting`, both read-only. Details, bulk import and how to turn it
off: [docs/plugins.md](../../docs/plugins.md).
