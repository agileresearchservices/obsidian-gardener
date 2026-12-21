# gardener-mcp

Lets Claude agents search and read your notes: an [MCP](https://modelcontextprotocol.io) server on this computer, read-only.

    pipx inject obsidian-gardener ./plugins/mcp          # or: pip install --no-deps -e plugins/mcp mcp==2.3.0 (see plugins/wispr)
    claude mcp add gardener -- gardener mcp              # Claude Code; Claude Desktop: add the same command to its MCP config

| Tool | What it does |
|---|---|
| `search_notes(query, limit, tags, folder)` | the same hybrid search as `gardener query` and the web page; empty query lists by filter |
| `read_note(path, max_chars)` | one note's text, by a path `search_notes` returned |
| `list_tags(prefix, limit)` | tags with how many notes carry each |
| `backlinks(path)` | notes that link to this one |

Read-only: nothing here changes a note or the index. A note is read only if the index knows it, and never through a symlink.
Whatever the agent reads goes to Claude, so with `"claude": false` in `config.json` every tool refuses. The search index must exist
(run a job or `gardener setup` first); Ollama is used for the meaning half of the search and without it results are keyword-only.
