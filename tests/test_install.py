"""install.sh, run against stand-in tools: nothing is installed or downloaded. And the packaging: a real pipx, but into a
temporary PIPX_HOME (it downloads the dependencies, so it runs only with GARDENER_PACKAGING=1, as scripts/check.sh does)."""
import json, os, pty, select, shutil, signal, subprocess, sys, time
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.sh"
NEEDED = ("git", "python3.12", "pipx", "temporal")


@pytest.fixture
def box(tmp_path):
    """A machine holding only the tools a test gives it. `calls` records what the stand-ins were asked to do."""
    tools, calls = tmp_path / "tools", tmp_path / "calls"
    tools.mkdir(); calls.touch()
    for real in ("sh", "dirname", "grep", "mkdir"):
        (tools / real).symlink_to(shutil.which(real))

    def stub(name, body="exit 0"):
        (tools / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n{body}\n')
        (tools / name).chmod(0o755)

    env = {"PATH": str(tools), "HOME": str(tmp_path / "home"), "GARDENER_APPS": str(tmp_path / "Applications")}

    def machine(os="Linux", have=NEEDED):
        stub("uname", f'[ "$1" = -m ] && echo x86_64 || echo {os}')
        for name in have:
            stub(name)

    def run(*args, os="Linux", have=NEEDED, piped=False):
        machine(os, have)
        cmd = ["sh", "-s", "--", *args] if piped else ["sh", str(SCRIPT), *args]
        return subprocess.run([str(tools / "sh"), *cmd[1:]], input=SCRIPT.read_text() if piped else "", capture_output=True, text=True,
                              cwd=tmp_path, env=env)

    def at_a_terminal(interrupt_on: str = "") -> tuple[int, str]:
        """Run it on a pseudo-terminal, as a person does; optionally press Ctrl-C once `interrupt_on` has been printed."""
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(tmp_path)
            os.execve(str(tools / "sh"), ["sh", str(SCRIPT)], env)
        out, deadline = b"", time.monotonic() + 30
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
                if interrupt_on and interrupt_on.encode() in out:
                    time.sleep(0.3)
                    os.write(fd, b"\x03")
                    interrupt_on = ""
        else:
            os.kill(pid, signal.SIGKILL)
        os.close(fd)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), out.decode()

    run.stub, run.calls, run.tools, run.machine, run.terminal = stub, lambda: calls.read_text(), tools, machine, at_a_terminal
    return run


def _record(tmp_path: Path) -> Path:
    return tmp_path / "home/.config/gardener/installed"


BREW = '[ "$1" = list ] && exit 1\nexit 0'     # a Homebrew that has none of them yet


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


def test_it_records_only_what_it_installed_and_never_pipx(box, tmp_path):
    brew_pipx = f'[ "$1 $2" = "install pipx" ] && /bin/ln -sf {shutil.which("true")} "{box.tools}/pipx"'
    box.stub("brew", f"{brew_pipx}\n{BREW}")
    r = box(os="Darwin", have=("python3.12",))
    assert r.returncode == 0, r.stderr
    assert "brew install pipx" in box.calls() and "brew install git" in box.calls()
    assert _record(tmp_path).read_text() == "brew temporal\nbrew ollama\n"
    assert box(os="Darwin", have=("python3.12",)).returncode == 0     # a second run does not list them twice
    assert _record(tmp_path).read_text() == "brew temporal\nbrew ollama\n"


def test_what_was_already_there_is_not_recorded(box, tmp_path):
    box.stub("brew", BREW)
    assert box(os="Darwin", have=NEEDED + ("ollama",)).returncode == 0
    assert "brew install" not in box.calls() and not _record(tmp_path).exists()


def test_a_formula_homebrew_already_had_is_not_recorded(box, tmp_path):
    box.stub("brew")            # `brew list` succeeds: installed, only not on PATH
    assert box(os="Darwin", have=("git", "python3.12", "pipx")).returncode == 0
    assert not _record(tmp_path).exists()


def test_dry_run_records_nothing(box, tmp_path):
    box.stub("brew", BREW)
    r = box("--dry-run", os="Darwin", have=())
    assert r.returncode == 0, r.stderr
    assert "+ brew install ollama" in r.stdout and not (tmp_path / "home").exists()


@pytest.mark.parametrize("folder", ["Applications", "home/Applications"])
def test_with_the_ollama_app_no_second_ollama_is_installed(box, tmp_path, folder):
    (tmp_path / folder / "Ollama.app").mkdir(parents=True)
    box.stub("brew", BREW)
    r = box(os="Darwin", have=NEEDED)
    assert r.returncode == 0, r.stderr
    assert "install ollama" not in box.calls() and "Ollama is required" not in r.stdout


OLD = 'case "$*" in "setup --help") exit 2 ;; esac'       # a Gardener from before `setup`


def test_an_older_gardener_without_setup_gets_advice_not_an_error(box):
    box.stub("gardener", OLD)
    r = box()
    assert r.returncode == 0, r.stderr
    assert "no guided set-up" in r.stdout and "#upgrading" in r.stdout
    status, out = box.terminal()
    assert status == 0 and "no guided set-up" in out and "Starting" not in out
    assert "gardener setup \n" not in box.calls()


def test_at_a_terminal_setup_starts_and_leaving_it_is_not_a_failure(box):
    box.machine()
    box.stub("gardener", '[ "$*" = setup ] && exit 1\nexit 0')
    status, out = box.terminal()
    assert status == 0 and "Starting the guided set-up" in out and "not finished" in out, out
    assert "gardener setup\n" in box.calls()


def test_ctrl_c_in_setup_is_not_a_failure(box):
    (box.tools / "sleep").symlink_to(shutil.which("sleep"))
    box.machine()
    box.stub("gardener", '[ "$*" = setup ] && { echo WAITING; exec sleep 20; }\nexit 0')
    status, out = box.terminal(interrupt_on="WAITING")
    assert status == 0 and "not finished" in out, out


# ---------------------------------------------------------------- packaging

VENV = "obsidian-gardener"


@pytest.fixture(scope="module")
def copy(tmp_path_factory):
    """This source as a clone and, from the same folder, as a git repository."""
    to = tmp_path_factory.mktemp("clone")
    listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT, capture_output=True, check=True)
    for name in filter(None, listed.stdout.decode().split("\0")):
        if (ROOT / name).is_file():
            (to / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, to / name)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "copy"]):
        subprocess.run(["git", *args], cwd=to, env=env, check=True, capture_output=True)
    return to


@pytest.mark.skipif(not (os.environ.get("GARDENER_PACKAGING") and shutil.which("pipx")),
                    reason="downloads packages: set GARDENER_PACKAGING=1 (needs pipx)")
@pytest.mark.parametrize("how", ["clone", "git"])
def test_pipx_adds_and_removes_the_ui_plugin(tmp_path, copy, how):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIPX_", "GARDENER_", "PYTHON", "VIRTUAL_ENV"))}
    env |= {"HOME": str(tmp_path / "home"), "PIPX_HOME": str(tmp_path / "pipx"), "PIPX_BIN_DIR": str(tmp_path / "bin"),
            "PIPX_MAN_DIR": str(tmp_path / "man"), "GARDENER_HOME": str(tmp_path / "gardener-home")}
    (tmp_path / "home").mkdir()
    python = tmp_path / "pipx/venvs" / VENV / "bin/python"
    gardener = str(tmp_path / "bin/gardener")

    def sh(*cmd, ok=True):
        r = subprocess.run([str(c) for c in cmd], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=900)
        assert not ok or r.returncode == 0, f"{cmd}\n{r.stdout}\n{r.stderr}"
        return r

    def has_ui() -> bool:
        return sh(python, "-c", "import gardener_ui.web", ok=False).returncode == 0

    source = str(copy) if how == "clone" else f"git+file://{copy}"
    install = ("pipx", "install", "--python", sys._base_executable, source)
    sh(*install)
    assert not has_ui()
    if how == "clone":       # what setup itself would install from
        plugin = sh(python, "-c", "from gardener.wizard import plugin_source; print(plugin_source('ui'))").stdout.strip()
        assert plugin == str(copy / "plugins/ui")
    else:                    # as from GitHub: the plugin comes from the very commit that is installed
        read = "from importlib.metadata import distribution as d; print(d('obsidian-gardener').read_text('direct_url.json'))"
        commit = json.loads(sh(python, "-c", read).stdout)["vcs_info"]["commit_id"]
        plugin = f"git+file://{copy}@{commit}#subdirectory=plugins/ui"
    add = ("pipx", "inject", "--force", VENV, plugin)          # the commands setup runs
    sh(*add)
    assert "--port" in sh(gardener, "ui", "--help").stdout

    # Upgrading in place keeps an injected plugin, at the version it was injected from: it has to be injected again
    sh(*install, "--force")
    assert has_ui()
    sh(*add)
    assert has_ui()
    sh("pipx", "uninject", VENV, "gardener-ui")
    assert not has_ui()
    assert sh(gardener, "--help").returncode == 0 and sh(gardener, "ui", ok=False).returncode == 2
    sh(python, "-c", "import gardener.cli, gardener.worker")
