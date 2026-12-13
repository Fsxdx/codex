#!/usr/bin/env bash
# Build and test a standalone Linux package. Never switch the user's daemon.
set -euo pipefail
export CODEX_REPO_ROOT
CODEX_REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$CODEX_REPO_ROOT"
output=${1:?pass an unused absolute package directory}
[[ "$output" == /* && ! -e "$output" ]] || { echo "Use a new absolute package path" >&2; exit 1; }
resources=${CODEX_RESOURCE_PACKAGE:-"$HOME/.codex/packages/app-server-daemon/current"}
[[ -x "$resources/codex-resources/bwrap" && -x "$resources/codex-path/rg" ]] ||
    { echo "Set CODEX_RESOURCE_PACKAGE to a standalone Linux Codex package" >&2; exit 1; }
export PATH="$HOME/.cargo/bin:$PATH"
export CARGO_BUILD_JOBS=${CARGO_BUILD_JOBS:-4}
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
export CARGO_NET_GIT_FETCH_WITH_CLI=true
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$CODEX_REPO_ROOT/codex-rs/target"}
cd codex-rs
# The release tag may bump workspace.package.version without updating path packages.
# Leave registry and git pins untouched, and restore the exact original file on exit.
python3 - <<'PY'
import os
from pathlib import Path
import subprocess
import sys
import time
import tomllib

sys.path.insert(0, str(Path(os.environ["CODEX_REPO_ROOT"]) / "scripts"))
from codex_package import v8

version = v8.resolved_v8_crate_version()
cache = Path.home() / ".cache/codex-fork" / f"v8-{version}"
cache.mkdir(parents=True, exist_ok=True)
target = f"{v8.V8_ARTIFACT_PROFILE}_x86_64-unknown-linux-gnu"
manifest = cache / f"rusty_v8_{target}.sha256"
archive = cache / f"librusty_v8_{target}.a.gz"
binding = cache / f"src_binding_{target}.rs"


def download(path):
    url = f"https://github.com/openai/codex/releases/download/rusty-v8-v{version}/{path.name}"
    tmp = path.with_suffix(f".{os.getpid()}.part")
    try:
        subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "--retry", "3",
                        "-o", tmp, f"{url}?t={time.time_ns()}"], check=True)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


if not manifest.is_file():
    download(manifest)
v8.verify_release_checksum_manifest(manifest, version=version)
checks = v8.load_checksums(manifest, {archive.name, binding.name})
for path in (archive, binding):
    if not v8.has_checksum(path, checks[path.name]):
        download(path)
    if not v8.has_checksum(path, checks[path.name]):
        raise RuntimeError(f"V8 checksum failed for {path.name}")
os.environ["RUSTY_V8_ARCHIVE"] = str(archive)
os.environ["RUSTY_V8_SRC_BINDING_PATH"] = str(binding)


lock = Path("Cargo.lock")
original = lock.read_bytes()
version = tomllib.loads(Path("Cargo.toml").read_text())["workspace"]["package"]["version"]
parts = original.decode().split("[[package]]")
for index, part in enumerate(parts[1:], 1):
    pkg = tomllib.loads(part)
    if "source" not in pkg and pkg.get("version") == "0.0.0":
        parts[index] = part.replace('version = "0.0.0"', f'version = "{version}"', 1)
adjusted = "[[package]]".join(parts).encode()
try:
    if adjusted != original:
        lock.write_bytes(adjusted)
    subprocess.run(["cargo", "build", "--locked", "-p", "codex-cli", "--bin", "codex",
                    "-p", "codex-exec-server-cli", "--bin", "codex-exec-server",
                    "-p", "codex-code-mode-host", "--bin", "codex-code-mode-host"], check=True)
finally:
    if adjusted != original and lock.read_bytes() == adjusted:
        lock.write_bytes(original)
PY
cd ..
bin="$CARGO_TARGET_DIR/debug"
python3 scripts/build_codex_package.py --target x86_64-unknown-linux-gnu \
    --package-dir "$output" --entrypoint-bin "$bin/codex" \
    --exec-server-bin "$bin/codex-exec-server" --code-mode-host-bin "$bin/codex-code-mode-host" \
    --rg-bin "$resources/codex-path/rg" --bwrap-bin "$resources/codex-resources/bwrap" --strip all
if [[ -d "$resources/codex-resources/voice" && ! -e "$output/codex-resources/voice" ]]; then
    cp -a "$resources/codex-resources/voice" "$output/codex-resources/"
fi
python3 scripts/check_daemon_package.py "$output" --client "$resources/bin/codex" --rollback "$resources"
python3 scripts/check_background_wake.py "$output/bin/codex"
