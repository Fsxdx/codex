#!/usr/bin/env bash
# Replay only the fork changes in a new clone. Conflicts leave the source checkout intact.
set -euo pipefail
cd "$(dirname "$0")/.."
base=${1:?pass the exact current upstream tag}
next=${2:?pass a stable upstream tag or latest}
dest=${3:?pass a new absolute checkout path}
mode=${4:-build}
[[ "$mode" == build || "$mode" == --prepare-only || "$mode" == --if-new ]] || exit 2
upstream=https://github.com/openai/codex.git
if [[ "$next" == latest ]]; then
    next=$(git ls-remote --tags --refs "$upstream" 'rust-v*' |
        sed -nE 's|^.*refs/tags/(rust-v[0-9]+\.[0-9]+\.[0-9]+)$|\1|p' | sort -V | tail -1)
fi
for tag in "$base" "$next"; do
    [[ "$tag" =~ ^rust-v[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
done
[[ "$dest" == /* ]] || exit 2
git merge-base --is-ancestor "$base" HEAD
if [[ "$mode" == --if-new ]]; then
    dest="$dest/$next-$(git rev-parse --short HEAD)"
    if [[ "$next" == "$base" || -f "$dest/.git/build-ok" ]]; then
        echo "Up to date with $next"
        exit 0
    fi
    if [[ -e "$dest" ]]; then
        echo "Inspect previous build in $dest" >&2
        exit 1
    fi
fi
git diff --quiet HEAD -- . || { echo "Commit changes before porting" >&2; exit 1; }
[[ ! -e "$dest" ]] || exit 2
git clone --origin upstream --depth 1 --branch "$next" "$upstream" "$dest"
git -C "$dest" switch -c "fork/$next"
git format-patch --stdout --no-signature "$base"..HEAD |
    git -C "$dest" -c user.name="$(git config user.name)" -c user.email="$(git config user.email)" am
git -C "$dest" diff --check "$next" HEAD
if [[ "$mode" == --prepare-only ]]; then
    exit 0
fi
bash "$dest/scripts/build-fork.sh" "$dest/codex-rs/target/package"
git -C "$dest" rev-parse HEAD > "$dest/.git/build-ok"
