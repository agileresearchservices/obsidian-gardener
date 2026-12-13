"""Custom search attributes: registered once, and a run is tagged with what it did."""
import uuid

import pytest

from gardener import attributes
from gardener.models import DriftConfig, ReorgInput
from tests.helpers import gardening


async def test_search_attributes_register_once_and_tag_a_run(tmp_path):
    async with gardening() as run:
        client = run.env.client
        try:
            added = await attributes.ensure(client)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"test server cannot register attributes: {e}")
        assert set(added) <= set(attributes.ALL) and await attributes.ensure(client) == []      # idempotent
        v = tmp_path / "v"; v.mkdir(); (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
        wid = str(uuid.uuid4())
        await run(ReorgInput(str(v), mode="frontmatter", state_path=str(tmp_path / "s.db"), git_dir=str(tmp_path / "s.git"), sync_check=False,
                             search_attributes=True, config=DriftConfig(frontmatter_defaults={"status": "current"})), wid)
        tsa = (await client.get_workflow_handle(wid).describe()).typed_search_attributes
        assert tsa.get(attributes.JOB) == "frontmatter" and "applied" in tsa.get(attributes.OUTCOMES) and "set_frontmatter" in tsa.get(attributes.ACTIONS)
