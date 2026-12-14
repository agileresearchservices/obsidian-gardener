import os, tempfile

# gardener reads GARDENER_HOME once, at import. Point it at a throwaway folder before anything imports gardener, so no test can read or
# write the developer's real ~/.gardener (a test once overwrote a real config.json).
os.environ["GARDENER_HOME"] = tempfile.mkdtemp(prefix="gardener-test-home-")
os.environ.pop("GARDENER_VAULT", None)
os.environ["GARDENER_NO_UPDATE_CHECK"] = "1"   # no test looks on GitHub for a newer version


def pytest_addoption(parser):
    parser.addoption("--update-goldens", action="store_true", help="re-record tests/goldens/*.json (then review the git diff and commit it)")
