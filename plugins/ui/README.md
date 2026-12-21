# gardener-ui

One page on this computer for Gardener: chat with Claude about your notes, search them, and watch Gardener work (Chat, Search, Work, Monitor).

    gardener setup     # choose it under Plugins
    gardener ui        # http://127.0.0.1:8765

It listens on 127.0.0.1 only. Every part but Chat only reads; Chat can start a change, and only after you approve its exact diff. The Temporal UI (http://localhost:8234) is separate and always there.
