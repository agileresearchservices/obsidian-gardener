# gardener-wispr

An optional Obsidian Gardener plugin that reads your Wispr Flow meetings. Without it, Gardener is unchanged.

Install it into the environment that already runs Gardener:

    pipx inject obsidian-gardener ./plugins/wispr      # a pipx install
    pip install ./plugins/wispr                        # or inside Gardener's venv

Turn it on in `~/.gardener/config.json` with `"plugins": ["wispr"]`, then sign in once:

    gardener wispr login
    gardener wispr list

It only ever calls two Wispr tools, `search_meetings` and `get_meeting`, both read-only. Your sign-in is kept in
`~/.gardener/wispr_token.json`, readable only by you. Delete that file to sign out.
