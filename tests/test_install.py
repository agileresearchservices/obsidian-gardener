"""install.sh, run against stand-in tools: nothing is installed or downloaded."""
import shutil, subprocess
from pathlib import Path
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "install.sh"
NEEDED = ("git", "python3.12", "pipx", "temporal")


@pytest.fixture
def box(tmp_path):
    """A machine holding only the tools a test gives it. `calls` records what the stand-ins were asked to do."""
    tools, calls = tmp_path / "tools", tmp_path / "calls"
    tools.mkdir(); calls.touch()
    for real in ("sh", "dirname", "grep"):
        (tools / real).symlink_to(shutil.which(real))

    def stub(name, body="exit 0"):
        (tools / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n{body}\n')
        (tools / name).chmod(0o755)

    def run(*args, os="Linux", have=NEEDED, piped=False):
        stub("uname", f'[ "$1" = -m ] && echo x86_64 || echo {os}')
        for name in have:
            stub(name)
        cmd = ["sh", "-s", "--", *args] if piped else ["sh", str(SCRIPT), *args]
        return subprocess.run([str(tools / "sh"), *cmd[1:]], input=SCRIPT.read_text() if piped else "", capture_output=True, text=True,
                              cwd=tmp_path, env={"PATH": str(tools), "HOME": str(tmp_path / "home")})

    run.stub, run.calls, run.tools = stub, lambda: calls.read_text(), tools
    return run


def test_installs_the_clone_it_was_run_from_with_a_supported_python(box):
    r = box()
    assert r.returncode == 0, r.stderr
    assert f"pipx install --python {box.tools}/python3.12 {SCRIPT.parent}" in box.calls()


def test_piped_from_curl_it_installs_from_github(box):
    r = box(piped=True)
    assert r.returncode == 0, r.stderr
    assert "git+https://github.com/agileresearchservices/obsidian-gardener@main" in box.calls()


def test_running_again_changes_nothing(box, tmp_path):
    bin_dir = tmp_path / "home/.local/bin"
    gardener = f"{bin_dir}/gardener"
    # the stand-in pipx really creates the command, as pipx does
    box.stub("pipx", f'[ "$1" = install ] && /bin/mkdir -p "{bin_dir}" && printf "#!/bin/sh\\n" > "{gardener}" && /bin/chmod +x "{gardener}"\nexit 0')
    have = tuple(n for n in NEEDED if n != "pipx")
    assert box(have=have).returncode == 0
    second = box(have=have)
    assert second.returncode == 0 and "already installed" in second.stdout
    assert box.calls().count("pipx install") == 1


def test_dry_run_runs_nothing(box):
    r = box("--dry-run", os="Darwin", have=())
    assert r.returncode != 0 and "brew.sh" in r.stderr
    box.stub("brew")
    r = box("--dry-run", os="Darwin", have=())
    assert r.returncode == 0, r.stderr
    assert "+ brew install python\n" in r.stdout and "+ brew install temporal" in r.stdout and "+ pipx install" in r.stdout
    assert "brew install" not in box.calls() and "pipx" not in box.calls()


def test_without_homebrew_it_asks_for_packages_instead_of_using_sudo(box):
    box.stub("apt-get")
    r = box(have=("git", "temporal"))
    assert r.returncode != 0 and "sudo apt-get install" in r.stdout
    assert "apt-get" not in box.calls()


def test_on_linux_without_homebrew_the_temporal_cli_is_downloaded(box):
    r = box("--dry-run", have=("git", "python3.12", "pipx", "curl"))
    assert r.returncode == 0, r.stderr
    assert "temporal_cli_1.10.2_linux_amd64.tar.gz" in r.stdout


def test_a_download_that_fails_its_checksum_is_not_installed(box, tmp_path):
    for real in ("mktemp", "rm"):
        (box.tools / real).symlink_to(shutil.which(real))
    box.stub("curl", 'for last; do :; done; echo tampered > "$last"')
    box.stub("sha256sum", "exit 1")
    r = box(have=("git", "python3.12", "pipx"))
    assert r.returncode != 0 and "checksum" in r.stderr
    assert not (tmp_path / "home/.local/bin/temporal").exists() and "pipx install" not in box.calls()


def test_unknown_option_is_refused(box):
    r = box("--force")
    assert r.returncode != 0 and "pipx" not in box.calls()


def test_pipx_sets_up_the_path_the_user_really_has(box, tmp_path):
    """The script adds ~/.local/bin to its own PATH; pipx must not see that, or it thinks there is nothing to do."""
    box.stub("pipx", f'[ "$1" = ensurepath ] && echo "ensurepath saw PATH=$PATH" >> "{tmp_path / "calls"}"\nexit 0')
    r = box(have=tuple(n for n in NEEDED if n != "pipx"))
    assert r.returncode == 0, r.stderr
    saw = [line for line in box.calls().splitlines() if line.startswith("ensurepath saw")]
    assert saw and str(tmp_path / "home/.local/bin") not in saw[0]
