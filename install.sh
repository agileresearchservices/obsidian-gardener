#!/bin/sh
# Installs Obsidian Gardener for your user, then starts the guided set-up (`gardener setup`), which asks about your vault,
# sign-ins and background services. This script itself only installs programs, and notes in ~/.config/gardener/installed the
# ones `gardener uninstall` may later offer to remove (the Temporal CLI and Ollama, when it installed them with Homebrew).
# Safe to run again: it adds only what is missing and never upgrades an installed Gardener (see docs/operations.md for that).
#
#   sh install.sh             install, then start the guided set-up
#   sh install.sh --dry-run   show what it would run, and change nothing
#
# Run from a clone, it installs that clone. Piped from curl, it installs from GitHub (branch or tag: GARDENER_REF, default main).
# It never runs sudo. With Homebrew, missing tools come from Homebrew. Without it (Linux), the Temporal CLI is downloaded into
# ~/.local/bin, and for anything else it prints the command for you to run.
set -eu

REPO=https://github.com/agileresearchservices/obsidian-gardener
# The Linux download is pinned: what you read here is what gets run. Update all three together (docs/operations.md, Releasing).
TEMPORAL_VERSION=1.10.2
TEMPORAL_SHA256_amd64=83393382bc386e64e6b18fd62e2f145662e38a130b075c9c71c4ff65eacf7894
TEMPORAL_SHA256_arm64=f56b84b9df7c2cccd066e6e6bced63692b15783b7876b456410cc3d7974fbcc3

say() { printf '%s\n' "$*"; }
die() { printf 'install: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
run() { say "+ $*"; [ -n "$dry" ] || "$@"; }

record() {   # what this script added, in the format of gardener/record.py; uninstall offers to remove only these
    file=$HOME/.config/gardener/installed
    if grep -qx "$1" "$file" 2>/dev/null; then return 0; fi
    mkdir -p "${file%/*}"
    printf '%s\n' "$1" >> "$file"
}

brew_install() {   # git, Python and pipx are never recorded: other programs may come to depend on them
    ours=
    case $1 in temporal|ollama) brew list --formula "$1" >/dev/null 2>&1 || ours=1 ;; esac
    run brew install "$1"
    if [ -n "$ours" ] && [ -z "$dry" ]; then record "brew $1"; fi
}

ollama_app() {   # the macOS app brings its own `ollama`, not always on PATH; a second copy from Homebrew would only confuse
    [ "$os" = Darwin ] && { [ -d "${GARDENER_APPS:-/Applications}/Ollama.app" ] || [ -d "$HOME/Applications/Ollama.app" ]; }
}

find_python() {   # 3.11 or newer; the plain python3 may be older than another one installed beside it
    for p in python3 python3.15 python3.14 python3.13 python3.12 python3.11; do
        if have "$p" && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            command -v "$p"; return 0
        fi
    done
    return 1
}

download_temporal() {
    case $(uname -m) in
        x86_64|amd64) arch=amd64 sum=$TEMPORAL_SHA256_amd64 ;;
        aarch64|arm64) arch=arm64 sum=$TEMPORAL_SHA256_arm64 ;;
        *) die "no Temporal CLI download for $(uname -m): see https://docs.temporal.io/cli/setup-cli" ;;
    esac
    url="https://github.com/temporalio/cli/releases/download/v$TEMPORAL_VERSION/temporal_cli_${TEMPORAL_VERSION}_linux_$arch.tar.gz"
    if [ -n "$dry" ]; then say "+ download $url to $bin/temporal"; return 0; fi
    tmp=$(mktemp -d)
    say "+ download $url"
    curl -fsSL "$url" -o "$tmp/temporal.tar.gz"
    if ! printf '%s  %s\n' "$sum" "$tmp/temporal.tar.gz" | sha256sum -c - >/dev/null 2>&1; then
        rm -rf "$tmp"
        die "the Temporal CLI download does not match its recorded checksum; nothing was installed from it"
    fi
    tar -xzf "$tmp/temporal.tar.gz" -C "$tmp" temporal
    mkdir -p "$bin"
    chmod +x "$tmp/temporal"
    mv "$tmp/temporal" "$bin/temporal"
    rm -rf "$tmp"
}

main() {
    dry=
    case ${1:-} in
        "") ;;
        --dry-run) dry=1 ;;
        *) die "unknown option '$1' (the only one is --dry-run)" ;;
    esac
    os=$(uname -s)
    case $os in Darwin|Linux) ;; *) die "macOS and Linux only" ;; esac
    bin=${PIPX_BIN_DIR:-$HOME/.local/bin}
    old_path=$PATH
    PATH=$PATH:$bin          # so a second run finds what the first one installed, before you open a new terminal

    # this clone if the script was run from one, else GitHub
    source="git+$REPO@${GARDENER_REF:-main}"
    if [ -f "$0" ] && [ "${0##*/}" = install.sh ]; then
        here=$(cd "$(dirname "$0")" && pwd)
        if grep -q '^name = "obsidian-gardener"' "$here/pyproject.toml" 2>/dev/null; then source=$here; fi
    fi

    installed=
    if have gardener; then installed=1; fi

    missing=
    if ! have git; then missing="$missing git"; fi
    if [ -z "$installed" ]; then     # an installed Gardener needs no Python or pipx from us
        if ! find_python >/dev/null; then missing="$missing python"; fi
        if ! have pipx; then missing="$missing pipx"; fi
    fi

    if have brew; then
        if ! have temporal; then missing="$missing temporal"; fi
        if ! have ollama && ! ollama_app; then missing="$missing ollama"; fi      # required: it makes the search index
        for tool in $missing; do
            brew_install "$tool"
        done
    else
        if ! have temporal && ! have curl; then missing="$missing curl"; fi
        if [ -n "$missing" ]; then
            say "Missing:$missing"
            if [ "$os" = Darwin ]; then die "install Homebrew (https://brew.sh), then run this again"; fi
            if have apt-get; then say "Run:  sudo apt-get update && sudo apt-get install -y git curl ca-certificates python3 python3-venv pipx"
            elif have dnf; then say "Run:  sudo dnf install -y git curl python3 pipx"
            else say "Install them with your package manager."
            fi
            die "then run this again (Python must be 3.11 or newer: https://www.python.org/downloads/)"
        fi
        if ! have temporal; then
            [ "$os" = Linux ] || die "install Homebrew (https://brew.sh) or the Temporal CLI (https://docs.temporal.io/cli/setup-cli), then run this again"
            download_temporal
        fi
        if ! have ollama && ! ollama_app; then say "Ollama is required and not installed: https://ollama.com/download (then: gardener setup)"; fi
    fi

    if [ -n "$installed" ]; then
        say "Gardener is already installed ($(command -v gardener)); left as it is. To upgrade: $REPO/blob/main/docs/operations.md#upgrading"
    else
        if [ -n "$dry" ]; then python=$(find_python || say python3)
        else python=$(find_python) || die "no Python 3.11 or newer found; see https://www.python.org/downloads/"
        fi
        run pipx install --python "$python" "$source"
    fi

    case ":$old_path:" in
        *":$bin:"*) ;;
        *)  # with the PATH you really have: shown the one extended above, pipx would think there is nothing to do
           say "+ pipx ensurepath"
           [ -n "$dry" ] || PATH=$old_path "$(command -v pipx)" ensurepath || true
           say "Open a new terminal so that $bin is on your PATH." ;;
    esac
    if [ -n "$dry" ]; then say "Dry run: nothing was changed."; return 0; fi
    say "Installed."
    # an older Gardener, left as it was above, may have no `setup` to start
    if have gardener && ! gardener setup --help </dev/null >/dev/null 2>&1; then
        say "The installed Gardener has no guided set-up. Upgrade it ($REPO/blob/main/docs/operations.md#upgrading), then: gardener setup"
        return 0
    fi
    # a terminal to ask in: under `curl | sh` stdin is the script itself, so the questions are read from the terminal
    if [ -t 1 ] && (: </dev/tty) 2>/dev/null && have gardener; then
        say "Starting the guided set-up (Ctrl-C to leave it for later: gardener setup)"
        trap : INT       # Ctrl-C ends the set-up, not this script
        gardener setup </dev/tty || say "Set-up is not finished. Carry on any time with: gardener setup"
        trap - INT
    else
        say "Next:"
        say "  gardener setup                  guided set-up"
        say "  gardener demo --offline         try it on a throwaway vault first"
    fi
}

main "$@"     # last line, so a download cut off part-way runs nothing
