import importlib.util
from pathlib import Path
import pytest
from gardener import cli

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("release_check", ROOT / "scripts/release_check.py")
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)

PY = '[project]\nversion = "0.2.0"\n'
LOG = "# Changelog\n\n## [Unreleased]\n\n## [0.2.0] - 2027-01-01\n### Added\n- a thing\n\n## [0.1.0]\n- older\n"


def test_version_flag_prints_the_pyproject_version(capsys):
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"gardener {rc.project_version((ROOT / 'pyproject.toml').read_text())}"


def test_release_notes_are_exactly_that_versions_section():
    assert rc.release_notes("v0.2.0", PY, LOG) == "### Added\n- a thing\n"


@pytest.mark.parametrize("tag,py,log,why", [
    ("v0.3.0", PY, LOG, "does not match"),
    ("v1.0.0", '[project]\nversion = "1.0.0"\n', "## [1.0.0]\n- x\n", "not 0.x.y"),
    ("v0.2.0", PY, "## [0.1.0]\n- older\n", "no '## \\[0.2.0\\]' section"),
    ("v0.2.0", PY, "## [0.2.0]\n\n## [0.1.0]\n- older\n", "no '## \\[0.2.0\\]' section"),
])
def test_release_guards_refuse(tag, py, log, why):
    with pytest.raises(ValueError, match=why):
        rc.release_notes(tag, py, log)


def test_the_repository_itself_is_releasable():
    py = (ROOT / "pyproject.toml").read_text()
    assert rc.release_notes("v" + rc.project_version(py), py, (ROOT / "CHANGELOG.md").read_text())


def test_the_installer_defaults_to_this_release():
    version = rc.project_version((ROOT / "pyproject.toml").read_text())
    assert f'@${{GARDENER_REF:-v{version}}}' in (ROOT / "install.sh").read_text()
