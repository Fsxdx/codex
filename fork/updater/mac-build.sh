#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
export CODEX_REPO_ROOT="$PWD"
root=$HOME/.local/share/codex-fork
export RUSTUP_HOME="$root/rustup" CARGO_HOME="$root/cargo" CARGO_TARGET_DIR="$root/target"
export PATH="$CARGO_HOME/bin:$root/tools/bin:/opt/homebrew/bin:$PATH"
export CARGO_PROFILE_RELEASE_OPT_LEVEL=2 CARGO_PROFILE_RELEASE_LTO=off CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 CARGO_BUILD_JOBS=6
export CARGO_INCREMENTAL=0 CARGO_NET_GIT_FETCH_WITH_CLI=true
export PYTHONDONTWRITEBYTECODE=1
output=${1:?supply an unused package destination}
resources=${CODEX_RESOURCE_PACKAGE:-"$HOME/.codex/packages/app-server-daemon/current"}
[[ "$output" == --schema || ( ! -e "$output" && "$output" == /* ) ]]
if [[ "$output" == --schema ]]; then export CARGO_TARGET_DIR="${CODEX_SCHEMA_TARGET:-$root/schema-target}"; fi
cd codex-rs
if grep -q '^v8 = "=152.2.0"' Cargo.toml && [[ -f "$HOME/.cache/codex-fork/v8-152.2.0/rusty_v8_ptrcomp_sandbox_release_aarch64-apple-darwin.sha256" ]]; then
    cache="$HOME/.cache/codex-fork/v8-152.2.0"
    export RUSTY_V8_ARCHIVE="$cache/librusty_v8_ptrcomp_sandbox_release_aarch64-apple-darwin.a.gz"
    export RUSTY_V8_SRC_BINDING_PATH="$cache/src_binding_ptrcomp_sandbox_release_aarch64-apple-darwin.rs"
    echo "feab9ae0384bebaa99c1d000654462c9d42123d587185c7876aaeef7d76ff749  $RUSTY_V8_ARCHIVE" | shasum -a 256 -c -
    echo "b9d5652ebca515eb2bf4c2ee4a6551b2567117b5aa720f430d2032616dd7e3b5  $RUSTY_V8_SRC_BINDING_PATH" | shasum -a 256 -c -
fi
python3 - "$output" <<'PY'
import os,subprocess,tomllib,sys
from pathlib import Path
sys.path.insert(0,'../scripts')
from codex_package.v8 import cargo_v8_env
os.environ.update(cargo_v8_env('aarch64-apple-darwin'))
lock=Path('Cargo.lock')
original=lock.read_bytes()
v=tomllib.loads(Path('Cargo.toml').read_text())['workspace']['package']['version']
parts=original.decode().split('[[package]]')
for i,p in enumerate(parts[1:],1):
    if 'source' not in tomllib.loads(p):
        parts[i]=p.replace('version = "0.0.0"', f'version = "{v}"',1)
adjusted='[[package]]'.join(parts).encode()
try:
    if adjusted!=original: lock.write_bytes(adjusted)
    if sys.argv[1]=='--schema':
        os.environ.update(CARGO_PROFILE_DEV_DEBUG='0',CODEX_APP_SERVER_SCHEMA_ROOT=str(Path('app-server-protocol/schema').resolve()),CODEX_APP_SERVER_SCHEMA_EXPERIMENTAL='1')
        test=['cargo','test','--locked','-p','codex-app-server-protocol','--lib']
        subprocess.run([*test,'schema_fixtures_tests::write_schema_fixtures_from_env','--','--exact','--ignored'],check=True)
        subprocess.run(test,check=True)
    else:
        subprocess.run('cargo build --locked --release -p codex-cli --bin codex -p codex-exec-server-cli --bin codex-exec-server -p codex-code-mode-host --bin codex-code-mode-host'.split(),check=True)
finally:
    if adjusted!=original and lock.read_bytes()==adjusted: lock.write_bytes(original)
PY
if [[ "$output" == --schema ]]; then exit 0; fi
cd ..
bin="$CARGO_TARGET_DIR/release"
python3 scripts/build_codex_package.py --target aarch64-apple-darwin --package-dir "$output" --entrypoint-bin "$bin/codex" --exec-server-bin "$bin/codex-exec-server" --code-mode-host-bin "$bin/codex-code-mode-host" --rg-bin "$resources/codex-path/rg" --strip all
if [[ -d "$resources/codex-resources/voice" && ! -d "$output/codex-resources/voice" ]]; then
    cp -R "$resources/codex-resources/voice" "$output/codex-resources/"
fi
for exe in "$output"/bin/*; do codesign --force --sign - "$exe"; codesign --verify "$exe"; done
python3 fork/tests/check_mac_daemon.py "$output" --client "$resources/bin/codex" --rollback "$resources"
python3 scripts/check_background_wake.py "$output/bin/codex"
