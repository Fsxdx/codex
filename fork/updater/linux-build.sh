#!/bin/bash
set -euo pipefail
umask 077
work=$PWD
# Invoke inside the build unit with a private home, outside all chat directories.
test ! -e "$HOME/.codex"
test ! -e "$HOME/codex-fork"
root=$HOME
source "$root/.local/share/codex-build/env"
export HOME="$root/.cache/codex-release" RUST_MIN_STACK=8388608 PYTHONDONTWRITEBYTECODE=1 GIT_TERMINAL_PROMPT=0
export RUSTUP_TOOLCHAIN=$(python3 -c 'import tomllib; print(tomllib.load(open("repo/codex-rs/rust-toolchain.toml","rb"))["toolchain"]["channel"])')
export CARGO_HOME="$HOME/.cargo" RUSTUP_HOME="$HOME/.rustup" CARGO_TARGET_DIR="$HOME/target"
export CARGO_PROFILE_RELEASE_OPT_LEVEL=2 CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 CARGO_PROFILE_RELEASE_LTO=off CARGO_PROFILE_RELEASE_DEBUG=0
export CARGO_BUILD_JOBS=8 CARGO_INCREMENTAL=0 CODEX_FORK_RELEASE=1
cd "$work/repo"
bash scripts/build-fork.sh "$work/package"
python3 fork/tests/check_open.py "$PWD" "$work/package/bin/codex"
"$work/package/bin/codex" --version
