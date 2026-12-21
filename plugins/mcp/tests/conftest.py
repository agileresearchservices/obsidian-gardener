import os, tempfile

# gardener reads GARDENER_HOME once, at import. Point it at a throwaway folder before anything imports gardener, so no test of this plugin
# can read or write the developer's real ~/.gardener (the core tests do the same in tests/conftest.py).
os.environ["GARDENER_HOME"] = tempfile.mkdtemp(prefix="gardener-test-home-")
os.environ["GARDENER_NO_UPDATE_CHECK"] = "1"


import pytest


@pytest.fixture(autouse=True)
def no_reranker_calls(monkeypatch):
    """search_notes reranks with Claude; a test must never reach the network or a real credential."""
    def refuse():
        raise RuntimeError("no Claude in tests")
    monkeypatch.setattr("gardener.rerank.new_client", refuse)
