def pytest_addoption(parser):
    parser.addoption("--update-goldens", action="store_true", help="re-record tests/goldens/*.json (then review the git diff and commit it)")
